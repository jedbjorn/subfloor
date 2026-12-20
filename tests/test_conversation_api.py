"""Feature #24 conversation API, idempotency, isolation, and SSE contracts."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
import sys
import tempfile
import time
import unittest
import zipfile
from contextlib import ExitStack, closing, redirect_stdout
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
ENGINE = ROOT / ".super-coder"
sys.path.insert(0, str(ROOT / "tests"))
sys.path.insert(0, str(ENGINE / "api"))
sys.path.insert(0, str(ENGINE / "scripts"))

import conversation_broker
import conversation_events
import conversation_launch
import conversation_retention
import conversation_routes
import sprint_participant_chats
from signin_fixture import sign_in
from conversation_adapters import NativeTurn, NormalizedEvent
from conversation_adapters import opencode as opencode_adapter
from segmented_response_traces import (
    HISTORICAL_SEGMENT_TRACES,
    PENDING_BOUNDARY_TRACE,
)


def apply_schema(con: sqlite3.Connection) -> None:
    con.executescript((ENGINE / "schema.sql").read_text())
    for migration in sorted((ENGINE / "migrations").glob("*.sql")):
        con.executescript(migration.read_text())
    con.execute("PRAGMA foreign_keys=ON")


def decoded(response):
    status, headers, body = response
    return status, dict(headers), json.loads(body)


class _DisconnectingWriter:
    def __init__(self) -> None:
        self.body = bytearray()
        self.drains = 0
        self.closed = False
        self.head_written = asyncio.Event()

    def write(self, value: bytes) -> None:
        self.body.extend(value)

    async def drain(self) -> None:
        self.drains += 1
        if self.drains == 1:
            self.head_written.set()
        elif b"data:" in self.body:
            raise ConnectionError("test client disconnected")

    def close(self) -> None:
        self.closed = True


class ConversationApiCase(unittest.TestCase):
    @staticmethod
    def runtime_status(harness: str) -> dict:
        versions = {
            "claude": ("2.1.222", "2.1.220", "2.2.0"),
            "codex": ("0.145.0", "0.145.0", "0.147.0"),
            "kimi": ("0.33.0", "0.30.0", "0.34.0"),
            "opencode": ("1.18.9", "1.18.9", "1.19.0"),
        }
        version, minimum, maximum = versions[harness]
        scope = conversation_routes.model_catalog.harness_versions.runtime_scope()
        return {
            "harness": harness, **scope, "version": version,
            "compatibility": "verified", "minimum_version": minimum,
            "maximum_version_exclusive": maximum,
            "verified_version": version, "error": None,
        }

    @classmethod
    def controlled_evidence(cls, harness: str, selector: str) -> dict:
        status = cls.runtime_status(harness)
        return {
            "runtime_status": status,
            "runtime_scope": {
                "runtime": status["runtime"],
                "runtime_identity": status["runtime_identity"],
            },
            "source_fingerprint": "f" * 64,
            **(
                {"advertised_options_by_model": {selector: ["low", "high"]}}
                if harness == "opencode"
                else {}
            ),
        }

    @classmethod
    def seed_controlled_route(
        cls, con: sqlite3.Connection, harness: str, model: str,
    ) -> None:
        status = cls.runtime_status(harness)
        now = datetime.now(timezone.utc).isoformat()
        con.execute(
            "INSERT OR IGNORE INTO model_catalog_generations ("
            "generation_id,payload_version,contract_version,started_at,"
            "completed_at,state,runtime,source_summary,harness_versions,"
            "source_fingerprints,error_summary,payload_digest"
            ") VALUES (?,?,?,?,?,'successful',?,'[]','{}','{}',NULL,?)",
            ("a" * 32, 6, 2, now, now, status["runtime"], "b" * 64),
        )
        opencode = harness == "opencode"
        con.execute(
            "INSERT INTO model_routes ("
            "harness,selector,provider_model,source,availability,"
            "headless_supported,high_effort_supported,supported_efforts,"
            "default_effort,cli_version,last_seen_at,stale,generation_id,"
            "evidence_kind,evidence_digest,source_fingerprint,harness_version,"
            "harness_compatibility,selector_binding,effort_metadata,"
            "adapter_metadata) VALUES (?,?,?,?,?,1,1,'[\"low\",\"high\"]',"
            "'high',?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                harness, model, model,
                "opencode-provider-api" if opencode else "codex-cache",
                "available", f"{harness} {status['version']}", now, 0,
                "a" * 32,
                "opencode-connected-variant" if opencode
                else "codex-model-cache",
                "e" * 64, "f" * 64, status["version"], "verified",
                json.dumps({"kind": "exact-model", "selector": model}),
                json.dumps({
                    "supported": ["low", "high"], "default": "high",
                    "digests": {"low": "d" * 64, "high": "e" * 64},
                    "native_variant_ids": {"low": "low", "high": "high"}
                    if opencode else {},
                    "adapter_metadata_by_effort": {
                        effort: {
                            "compatibility_manifest": "opencode-1.18.9-v1",
                            "provider_family": "openai-ai-sdk",
                            "variant_options": {"reasoningEffort": effort},
                        }
                        for effort in ("low", "high")
                    } if opencode else {},
                }),
                json.dumps({
                    "compatibility_manifest": "opencode-1.18.9-v1",
                    "provider_family": "openai-ai-sdk",
                    "variant_options_by_effort": {
                        effort: {"reasoningEffort": effort}
                        for effort in ("low", "high")
                    },
                }) if opencode else "{}",
            ),
        )

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db_path = self.root / "shell.db"
        con = sqlite3.connect(self.db_path)
        apply_schema(con)
        con.execute(
            "INSERT INTO users (user_id,username,is_active) "
            "VALUES (1,'operator',1),(2,'other',1)"
        )
        con.execute(
            "INSERT INTO shells "
            "(shell_id,display_name,shortname,flavor,system_prompt,user_id,"
            "api_key) VALUES "
            "(1,'Dev','dev','dev','prompt',1,'shell-token'),"
            "(2,'Review','review','dev','prompt',1,'review-token'),"
            "(3,'Admin','ADM1','admin','prompt',1,'admin-token')"
        )
        default_model = con.execute(
            "SELECT model FROM flavor_defaults "
            "WHERE flavor='dev' AND harness='codex'"
        ).fetchone()[0]
        self.seed_controlled_route(con, "codex", default_model)
        con.commit()
        con.close()
        (self.root / ".sc-worktrees" / "dev").mkdir(parents=True)
        (self.root / ".sc-worktrees" / "review").mkdir(parents=True)
        self.browser = sign_in(self, host="localhost:8800")

        patches = (
            mock.patch.object(conversation_routes, "DB_PATH", self.db_path),
            mock.patch.object(conversation_routes.run_mod, "REPO_ROOT", self.root),
            mock.patch.object(
                conversation_routes.conversation_broker,
                "notify_commit",
                return_value=True,
            ),
            mock.patch.object(
                conversation_routes,
                "_wait_for_cli_release",
                return_value=None,
            ),
            mock.patch.object(
                conversation_routes,
                "_live_shell_session",
                return_value=None,
            ),
            mock.patch.object(
                conversation_routes.model_catalog,
                "harness_runtime_status",
                side_effect=self.runtime_status,
            ),
            mock.patch.object(
                conversation_routes.model_catalog,
                "controlled_route_evidence",
                side_effect=self.controlled_evidence,
            ),
        )
        for patch in patches:
            patch.start()
            self.addCleanup(patch.stop)

    def connect(self):
        con = sqlite3.connect(self.db_path)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        return con

    def headers(self, *, key: str | None = None, extra: dict | None = None) -> str:
        # The operator is a signed-in browser (Feature #94): every request
        # carries the session cookie the fixture published.
        values = {"Host": "localhost:8800", "Cookie": self.browser.cookie,
                  **(extra or {})}
        if key is not None:
            values["Idempotency-Key"] = key
        return "\r\n".join(f"{name}: {value}" for name, value in values.items())

    def request(
        self,
        method: str,
        path: str,
        *,
        body: dict | None = None,
        key: str | None = None,
        extra_headers: dict | None = None,
    ):
        return decoded(
            conversation_routes.handle(
                method,
                path,
                self.headers(key=key, extra=extra_headers),
                json.dumps(body).encode() if body is not None else b"",
            )
        )

    def create(self, key: str = "create-1", **changes) -> dict:
        body = {"shell_id": 1, "harness": "codex", **changes}
        status, _, obj = self.request("POST", "/api/conversations", body=body, key=key)
        self.assertEqual(status, 201, obj)
        return obj

    def seed_sprint_conversation(self) -> str:
        with self.connect() as con:
            con.execute(
                "INSERT INTO roadmap (feature_id,title,roadmap_status) "
                "VALUES (31,'Collaborative orchestration','in_progress')"
            )
            con.execute(
                "INSERT INTO sprints "
                "(sprint_id,feature_id,originating_planner_shell_id,"
                "merge_grant_enabled) VALUES (7,31,1,1)"
            )
            con.execute(
                "INSERT INTO sprint_participants "
                "(sprint_id,shell_id,role,harness,model,effort,disposition) "
                "VALUES (7,2,'reviewer','codex','gpt-test','high','idle')"
            )
            con.execute(
                "UPDATE sprints SET conformance_reviewer_shell_id=2,"
                "conformance_owner_generation=1,lifecycle='armed' "
                "WHERE sprint_id=7"
            )
            participant_id = con.execute(
                "INSERT INTO sprint_participants "
                "(sprint_id,shell_id,role,harness,model,effort,disposition) "
                "VALUES (7,1,'planner','codex','gpt-test','high','active')"
            ).lastrowid
            return sprint_participant_chats.create_wake_conversation(
                con,
                wake_id=1,
                sprint_id=7,
                participant_id=int(participant_id),
            )

    def seed_conversation(
        self,
        con: sqlite3.Connection,
        *,
        number: int,
        shell_id: int = 1,
        owner_user_id: int = 1,
        state: str = "closed",
        starred: bool = False,
        activity: str | None = None,
        worktree: str | None = None,
    ) -> str:
        conversation_id = f"cv_{number:032x}"
        timestamp = activity or f"2026-07-30 12:{number % 60:02d}:00"
        con.execute(
            "INSERT INTO conversations "
            "(conversation_id,shell_id,owner_user_id,harness,effort,"
            "worktree,state,title,starred,creation_idempotency_key,"
            "creation_request_hash,created_at,last_activity_at,closed_at) "
            "VALUES (?,?,?,'codex','high',?,?,?,?,?,?,?, ?,?)",
            (
                conversation_id,
                shell_id,
                owner_user_id,
                worktree or str(self.root / ".sc-worktrees" / "dev"),
                state,
                f"Fixture {number}",
                int(starred),
                f"fixture-{number}",
                f"hash-{number}",
                timestamp,
                timestamp,
                timestamp if state == "closed" else None,
            ),
        )
        return conversation_id

    def seed_transcript(
        self,
        con: sqlite3.Connection,
        *,
        conversation_id: str,
        turns: int = 1,
        deltas_per_turn: int = 4000,
        delta_text: str = "x",
    ) -> tuple[list[int], int]:
        sequence = 0
        message_ids: list[int] = []
        for turn in range(turns):
            body = f"prompt {turn}"
            cursor = con.execute(
                "INSERT INTO conversation_messages "
                "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                "idempotency_key,request_hash,state,completed_at) "
                "VALUES (?,'user','operator','prompt',?,?,?,'completed',datetime('now'))",
                (conversation_id, body, f"prompt-{turn}", f"hash-{turn}"),
            )
            message_id = int(cursor.lastrowid)
            message_ids.append(message_id)
            run = con.execute(
                "INSERT INTO conversation_runs "
                "(conversation_id,shell_id,trigger_message_id,lease_owner,"
                "lease_expires_at,state,started_at,ended_at) "
                "VALUES (?,1,?,'fixture','2026-07-30 13:00:00','succeeded',"
                "'2026-07-30 12:00:00','2026-07-30 12:01:00')",
                (conversation_id, message_id),
            )
            run_id = int(run.lastrowid)
            sequence += 1
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'message.accepted',?, ?,NULL)",
                (
                    conversation_id,
                    sequence,
                    json.dumps({"text": body}),
                    message_id,
                ),
            )
            sequence += 1
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'run.started','{}',?,?)",
                (conversation_id, sequence, message_id, run_id),
            )
            con.executemany(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'assistant.delta',?,?,?)",
                (
                    (
                        conversation_id,
                        sequence + offset,
                        json.dumps({"text": delta_text}),
                        message_id,
                        run_id,
                    )
                    for offset in range(1, deltas_per_turn + 1)
                ),
            )
            sequence += deltas_per_turn
            sequence += 1
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'run.completed','{}',?,?)",
                (conversation_id, sequence, message_id, run_id),
            )
        return message_ids, sequence

    def seed_segmented_trace(
        self,
        con: sqlite3.Connection,
        *,
        conversation_id: str,
        events: tuple[tuple[str, dict], ...],
        active: bool = False,
        body: str = "trace prompt",
        start_sequence: int = 0,
    ) -> tuple[int, int, int]:
        message = con.execute(
            "INSERT INTO conversation_messages "
            "(conversation_id,sender_kind,sender_ref,message_kind,body,"
            "idempotency_key,request_hash,state,completed_at) "
            "VALUES (?,'user','operator','prompt',?,?,?, ?,?)",
            (
                conversation_id,
                body,
                f"trace-{start_sequence}-{body}",
                f"hash-{start_sequence}-{body}",
                "running" if active else "completed",
                None if active else "2026-07-30 12:01:00",
            ),
        )
        message_id = int(message.lastrowid)
        run = con.execute(
            "INSERT INTO conversation_runs "
            "(conversation_id,shell_id,trigger_message_id,lease_owner,"
            "lease_expires_at,state,started_at,ended_at) "
            "VALUES (?,1,?,'fixture','2026-07-30 13:00:00',?,"
            "'2026-07-30 12:00:00',?)",
            (
                conversation_id,
                message_id,
                "running" if active else "succeeded",
                None if active else "2026-07-30 12:01:00",
            ),
        )
        run_id = int(run.lastrowid)
        sequence = start_sequence + 1
        con.execute(
            "INSERT INTO conversation_events "
            "(conversation_id,sequence,event_type,payload,message_id,run_id) "
            "VALUES (?,?,'message.accepted',?,?,NULL)",
            (conversation_id, sequence, json.dumps({"text": body}), message_id),
        )
        sequence += 1
        con.execute(
            "INSERT INTO conversation_events "
            "(conversation_id,sequence,event_type,payload,message_id,run_id) "
            "VALUES (?,?,'run.started','{}',?,?)",
            (conversation_id, sequence, message_id, run_id),
        )
        for event_type, payload in events:
            sequence += 1
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,?,?,?,?)",
                (
                    conversation_id,
                    sequence,
                    event_type,
                    json.dumps(payload),
                    message_id,
                    run_id,
                ),
            )
        if active:
            con.execute(
                "UPDATE conversations SET state='running' WHERE conversation_id=?",
                (conversation_id,),
            )
        else:
            sequence += 1
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'run.completed','{}',?,?)",
                (conversation_id, sequence, message_id, run_id),
            )
        return message_id, run_id, sequence

    def assert_historical_segment_trace(self, name: str) -> None:
        trace = next(
            item for item in HISTORICAL_SEGMENT_TRACES if item["name"] == name
        )
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=710,
                state="closed",
            )
            _message_id, run_id, _through = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=trace["events"],
            )
            con.commit()

        status, _, transcript = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )
        self.assertEqual(status, 200, transcript)
        actual = []
        for item in transcript["items"]:
            if item["kind"] == "user":
                continue
            if item["kind"] == "assistant":
                actual.append((
                    item["item_id"],
                    item["kind"],
                    item.get("segment_anchor_sequence"),
                    item["first_sequence"],
                    item["last_sequence"],
                    item["text"],
                ))
            else:
                actual.append((
                    item["item_id"],
                    item["kind"],
                    None,
                    item["sequence"],
                    item["sequence"],
                    item["activity_type"],
                ))
        expected = []
        for kind, anchor, first, last, value in trace["expected"]:
            item_id = (
                f"run:{run_id}:assistant:{anchor}"
                if kind == "assistant"
                else f"event:{anchor}"
            )
            expected.append((item_id, kind, anchor if kind == "assistant" else None,
                             first, last, value))
        self.assertEqual(actual, expected)
        self.assertEqual(transcript["projection_version"], 3)

    def test_creation_observation_is_post_commit_and_cannot_fail_create(self):
        def observer(db_path, conversation_id):
            probe = sqlite3.connect(db_path, timeout=0.1)
            try:
                probe.execute("BEGIN IMMEDIATE")
                probe.rollback()
            finally:
                probe.close()
            raise RuntimeError("Git unavailable")

        with mock.patch.object(
            conversation_routes.conversation_git_targets,
            "observe_and_persist",
            side_effect=observer,
        ) as observe:
            created = self.create()

        observe.assert_called_once_with(
            self.db_path,
            created["conversation_id"],
            runner=mock.ANY,
            connect=mock.ANY,
            now=None,
        )
        con = self.connect()
        try:
            self.assertEqual(
                con.execute(
                    "SELECT state FROM conversations WHERE conversation_id=?",
                    (created["conversation_id"],),
                ).fetchone()[0],
                "idle",
            )
        finally:
            con.close()

    def test_create_prepares_never_booted_worktree_on_first_turn(self):
        worktree = self.root / ".sc-worktrees" / "dev"
        worktree.rmdir()
        created = self.create()
        self.assertEqual(
            created["route"]["effort"],
            "high",
            "headless effort must be resolved and immutable at creation",
        )
        self.assertFalse(worktree.exists())
        con = self.connect()
        try:
            row = con.execute(
                "SELECT worktree,effort FROM conversations "
                "WHERE conversation_id=?",
                (created["conversation_id"],),
            ).fetchone()
        finally:
            con.close()
        self.assertEqual(Path(row["worktree"]), worktree)
        self.assertEqual(row["effort"], "high")


class ConversationResourceTest(ConversationApiCase):
    _real_runtime_status = staticmethod(
        conversation_routes.model_catalog.harness_runtime_status
    )
    _real_controlled_evidence = staticmethod(
        conversation_routes.model_catalog.controlled_route_evidence
    )
    _probe_selectors = {
        "claude": "sonnet",
        "codex": "gpt-probe",
        "kimi": "configured-alias",
        "opencode": "openai/gpt-probe",
        "vibe": "devstral-latest",
    }

    def inject_create_probe_counter(self, stack: ExitStack):
        """Use real version admission and source readers with fake CLI output."""
        catalog = conversation_routes.model_catalog
        versions = catalog.harness_versions.MAINTAINED_OBSERVED_VERSIONS
        calls = []
        observations = []

        def run(command, **_kwargs):
            self.assertEqual(command[1:], ["--version"])
            calls.append(command[0])
            return SimpleNamespace(
                returncode=0, stdout=versions[command[0]], stderr=""
            )

        def evidence(harness, selector):
            observation = self._real_controlled_evidence(harness, selector)
            observations.append(observation)
            return observation

        codex_home = self.root / "codex-probe"
        codex_home.mkdir()
        (codex_home / "models_cache.json").write_text(json.dumps({
            "models": [{
                "slug": self._probe_selectors["codex"],
                "supported_reasoning_levels": [{"effort": "high"}],
                "default_reasoning_level": "high",
            }],
        }))
        kimi_home = self.root / "kimi-probe"
        kimi_home.mkdir()
        (kimi_home / "config.toml").write_text(
            '[models.configured-alias]\nprovider = "moonshot"\n'
            'model = "kimi-k2"\nsupport_efforts = ["high"]\n'
            'default_effort = "high"\n'
        )
        patches = (
            mock.patch.dict(catalog.os.environ, {
                "CODEX_HOME": str(codex_home),
                "KIMI_CODE_HOME": str(kimi_home),
            }),
            mock.patch.object(catalog.shutil, "which", side_effect=lambda name: name),
            mock.patch.object(catalog.subprocess, "run", side_effect=run),
            mock.patch.object(
                catalog, "harness_runtime_status", side_effect=self._real_runtime_status
            ),
            mock.patch.object(catalog, "controlled_route_evidence", side_effect=evidence),
            mock.patch.object(catalog, "opencode_connected_models", return_value=[{
                "id": self._probe_selectors["opencode"],
                "provider": "openai", "provider_model": "gpt-probe",
                "cli_version": versions["opencode"],
                "native_variant_ids": {"high": "high"},
            }]),
            mock.patch.object(
                conversation_routes.conversation_git_targets,
                "observe_and_persist", return_value=None,
            ),
        )
        for patch in patches:
            stack.enter_context(patch)

        # Persist the same local source evidence a catalog refresh would write.
        # Creation must retain the existing freshness and fingerprint checks.
        statuses = catalog.harness_versions.compatibility_status(("claude", "codex", "kimi"))
        with self.connect() as con:
            catalog.persist_routes(con, {
                "fetched_at": datetime.now(timezone.utc).isoformat(),
                "stale": False,
                "verification": {"harnesses": statuses},
                "harnesses": {
                    "claude": {"models": catalog._from_claude_cli(run)},
                    "codex": {"models": catalog._from_codex_cache(catalog.os.environ, run)},
                    "kimi": {"models": catalog._from_kimi_config(catalog.os.environ, run)},
                },
            }, publication_locked=True)
        calls.clear()
        compatibility = stack.enter_context(mock.patch.object(
            catalog.harness_versions, "compatibility_status",
            wraps=catalog.harness_versions.compatibility_status,
        ))
        return calls, compatibility, observations

    @staticmethod
    def admit_vibe_for_probe_test(stack: ExitStack) -> None:
        # Vibe has no shipped browser adapter. Admit it only in these tests to
        # exercise the generic create probe path without adding support.
        harnesses = (*conversation_routes._BROWSER_HARNESSES, "vibe")
        stack.enter_context(mock.patch.multiple(
            conversation_routes,
            ADAPTER_TYPES={**conversation_routes.ADAPTER_TYPES, "vibe": object()},
            _BROWSER_HARNESSES=harnesses,
            _BROWSER_HARNESS_SQL=",".join("?" for _ in harnesses),
        ))

    def test_create_probes_selected_harness_once(self) -> None:
        with ExitStack() as stack:
            calls, compatibility, observations = self.inject_create_probe_counter(stack)
            self.admit_vibe_for_probe_test(stack)
            for harness, selector in self._probe_selectors.items():
                for model in (None, selector):
                    with self.subTest(harness=harness, model=model):
                        calls.clear()
                        compatibility.reset_mock()
                        observations.clear()
                        status, _, created = self.request(
                            "POST", "/api/conversations",
                            body={"shell_id": 1, "harness": harness, "model": model},
                            key=f"probe-{harness}-{model}",
                        )
                        self.assertEqual(status, 201, created)
                        self.assertEqual(calls, [harness])
                        compatibility.assert_called_once_with((harness,))
                        if model is not None and harness != "vibe":
                            self.assertEqual(len(observations), 1)
                            self.assertEqual(
                                observations[0]["runtime_status"]["observed_version"],
                                conversation_routes.model_catalog.harness_versions
                                .MAINTAINED_OBSERVED_VERSIONS[harness],
                            )

    def test_consecutive_creates_each_probe_selected_harness(self) -> None:
        with ExitStack() as stack:
            calls, compatibility, _ = self.inject_create_probe_counter(stack)
            self.admit_vibe_for_probe_test(stack)
            for harness, selector in self._probe_selectors.items():
                with self.subTest(harness=harness):
                    calls.clear()
                    compatibility.reset_mock()
                    for request_number in (1, 2):
                        status, _, created = self.request(
                            "POST", "/api/conversations",
                            body={"shell_id": 1, "harness": harness, "model": selector},
                            key=f"probe-consecutive-{harness}-{request_number}",
                        )
                        self.assertEqual(status, 201, created)
                        self.assertEqual(calls, [harness] * request_number)
                    self.assertEqual(
                        compatibility.call_args_list,
                        [mock.call((harness,)), mock.call((harness,))],
                    )

    def test_failed_create_discards_harness_probe_observation(self) -> None:
        with ExitStack() as stack:
            calls, compatibility, _ = self.inject_create_probe_counter(stack)
            status, _, refused = self.request(
                "POST", "/api/conversations",
                body={"shell_id": 1, "harness": "claude", "model": "missing-alias"},
                key="probe-failed",
            )
            self.assertEqual(status, 422, refused)
            self.assertEqual(calls, ["claude"])
            status, _, created = self.request(
                "POST", "/api/conversations",
                body={"shell_id": 1, "harness": "claude", "model": "sonnet"},
                key="probe-after-failure",
            )
            self.assertEqual(status, 201, created)
            self.assertEqual(calls, ["claude", "claude"])
            self.assertEqual(
                compatibility.call_args_list,
                [mock.call(("claude",)), mock.call(("claude",))],
            )

    def test_unregistered_vibe_create_is_rejected_without_probing(self) -> None:
        with ExitStack() as stack:
            calls, compatibility, _ = self.inject_create_probe_counter(stack)
            status, _, refused = self.request(
                "POST", "/api/conversations",
                body={"shell_id": 1, "harness": "vibe", "model": None},
                key="probe-unregistered-vibe",
            )
            self.assertEqual(status, 422, refused)
            self.assertEqual(refused["error"]["code"], "HARNESS_CONVERSATION_UNSUPPORTED")
            self.assertEqual(calls, [])
            compatibility.assert_not_called()

    def test_opencode_orphan_adoption_reuses_create_version_probe(self) -> None:
        with ExitStack() as stack:
            calls, compatibility, _ = self.inject_create_probe_counter(stack)
            version = conversation_routes.model_catalog.harness_versions.MAINTAINED_OBSERVED_VERSIONS["opencode"]
            transport = mock.Mock()
            transport.request.side_effect = lambda method, path: (
                {"healthy": True, "version": version}
                if path == "/global/health" else {
                    "connected": ["openai"],
                    "all": [{"id": "openai", "models": {
                        "gpt-probe": {"variants": {"high": {}}},
                    }}],
                }
            )
            for patch in (
                mock.patch.object(
                    conversation_routes.model_catalog, "opencode_connected_models",
                    side_effect=opencode_adapter.connected_models,
                ),
                mock.patch.object(opencode_adapter, "_SERVER_PROCESS", None),
                mock.patch.object(opencode_adapter, "_SERVER_ENDPOINT", "http://127.0.0.1:4096"),
                mock.patch.object(opencode_adapter, "_SERVER_PASSWORD", None),
                mock.patch.object(opencode_adapter, "_read_server_state", return_value={
                    "pid": 12345, "port": 4096, "password": "orphan-password",
                }),
                mock.patch.object(opencode_adapter, "_server_healthy", side_effect=(
                    lambda endpoint, password: password == "orphan-password"
                )),
                mock.patch.object(opencode_adapter, "UrlHttpTransport", return_value=transport),
            ):
                stack.enter_context(patch)
            status, _, created = self.request(
                "POST", "/api/conversations",
                body={"shell_id": 1, "harness": "opencode", "model": "openai/gpt-probe"},
                key="probe-opencode-adoption",
            )
            self.assertEqual(status, 201, created)
            self.assertEqual(opencode_adapter._SERVER_PASSWORD, "orphan-password")
            self.assertEqual(calls, ["opencode"])
            compatibility.assert_called_once_with(("opencode",))

    def test_unknown_harness_new_chat_is_rejected_without_a_row(self) -> None:
        status, _, error = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "unsupported", "model": None},
            key="unsupported-without-route",
        )

        self.assertEqual(status, 422, error)
        self.assertEqual(error["error"], {
            "code": "HARNESS_CONVERSATION_UNSUPPORTED",
            "message": "harness 'unsupported' has no browser conversation adapter",
            "details": {},
        })
        with closing(self.connect()) as con:
            count = con.execute(
                "SELECT COUNT(*) FROM conversations WHERE harness='unsupported'"
            ).fetchone()[0]
        self.assertEqual(count, 0)

    def test_removed_harness_history_is_ordinary_not_found(self) -> None:
        conversation_id = "cv_" + "d" * 32
        with closing(self.connect()) as con:
            con.execute(
                "INSERT INTO conversations ("
                "conversation_id,shell_id,owner_user_id,harness,worktree,state,"
                "creation_idempotency_key,creation_request_hash,closed_at) "
                "VALUES (?,1,1,'unsupported',?,'closed','removed-history','removed-hash',"
                "'2026-08-28 00:01:00')",
                (conversation_id, str(self.root / ".sc-worktrees/dev")),
            )
            con.commit()

        detail_status, _, detail = self.request(
            "GET", f"/api/conversations/{conversation_id}"
        )
        list_status, _, listing = self.request("GET", "/api/conversations")

        self.assertEqual(detail_status, 404, detail)
        self.assertEqual(detail["error"], {
            "code": "CONVERSATION_NOT_FOUND",
            "message": "conversation does not exist",
            "details": {},
        })
        self.assertEqual(list_status, 200, listing)
        self.assertEqual(listing, {"items": [], "next_cursor": None})
        with closing(self.connect()) as con:
            purge_input = con.execute(
                "SELECT harness,state FROM conversations WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
        self.assertEqual(tuple(purge_input), ("unsupported", "closed"))

    def test_write_contention_returns_a_retryable_service_error(self) -> None:
        with mock.patch.object(
            conversation_routes.db_driver,
            "write_transaction",
            side_effect=sqlite3.OperationalError("database is locked"),
        ):
            status, _, error = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "codex"},
                key="busy-create",
            )
        self.assertEqual(status, 503)
        self.assertEqual(error["error"]["code"], "ENGINE_DB_BUSY")
        self.assertEqual(error["error"]["details"]["retry_after"], 2)

    def test_cli_release_drain_runs_before_the_write_transaction(self) -> None:
        def assert_writer_is_unlocked(shell) -> None:
            contender = self.connect()
            try:
                contender.execute("PRAGMA busy_timeout=10")
                contender.execute("BEGIN IMMEDIATE")
                contender.rollback()
            finally:
                contender.close()
            return None

        with mock.patch.object(
            conversation_routes,
            "_wait_for_cli_release",
            side_effect=assert_writer_is_unlocked,
        ):
            created = self.create(key="drain-before-write-lock")
        self.assertEqual(created["state"], "idle")

    def test_create_rechecks_cli_owner_after_the_drain(self) -> None:
        with mock.patch.object(
            conversation_routes,
            "_live_shell_session",
            return_value="busy",
        ):
            status, _, error = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "codex"},
                key="cli-raced-after-drain",
            )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "SHELL_BUSY")

    def test_creating_a_chat_refuses_a_live_cli_owner(self) -> None:
        with mock.patch.object(
            conversation_routes,
            "_wait_for_cli_release",
            return_value="busy",
        ):
            status, _, error = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "codex"},
                key="cli-owned-shell",
            )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "SHELL_BUSY")
        self.assertIn("live CLI session", error["error"]["message"])

    def test_orphaned_cli_owner_refusal_names_the_holders_to_confirm(self) -> None:
        # Issue #1599: a disconnected `enter` session held the slot and the
        # refusal named nothing — no pid to verify, nothing the GUI could kill.
        holder = {"pid": 4242, "start_ticks": 990, "orphaned": "client-gone",
                  "claimed": False}
        with mock.patch.object(
            conversation_routes,
            "_wait_for_cli_release",
            return_value="orphan",
        ), mock.patch.object(
            conversation_routes.run_mod.shell_liveness,
            "cli_holders",
            return_value=[holder],
        ):
            status, _, error = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "codex"},
                key="orphan-owned-shell",
            )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "SHELL_BUSY")
        self.assertIn("pid 4242 client-gone", error["error"]["message"])
        self.assertEqual(error["error"]["details"]["holders"], [holder])
        self.assertEqual(error["error"]["details"]["shell_id"], 1)

    def release(self, body: dict):
        return self.request(
            "POST", "/api/conversations/shell-release", body=body
        )

    def test_shell_release_kills_exactly_the_confirmed_identities(self) -> None:
        liveness = conversation_routes.run_mod.shell_liveness
        with mock.patch.object(liveness, "release", return_value=[]) as release:
            status, _, result = self.release({
                "shell_id": 1,
                "holders": [{"pid": 4242, "start_ticks": 990}],
            })
        self.assertEqual(status, 200, result)
        self.assertEqual(result, {"shell_id": 1, "released": True})
        release.assert_called_once_with(
            "dev", [{"pid": 4242, "start_ticks": 990}]
        )

    def test_shell_release_refuses_holders_the_operator_was_not_shown(self) -> None:
        liveness = conversation_routes.run_mod.shell_liveness
        current = [{"pid": 5151, "start_ticks": 7, "orphaned": None,
                    "claimed": False}]
        with mock.patch.object(
            liveness, "release", side_effect=liveness.HoldersChanged(current)
        ):
            status, _, error = self.release({
                "shell_id": 1,
                "holders": [{"pid": 4242, "start_ticks": 990}],
            })
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "SHELL_HOLDERS_CHANGED")
        self.assertEqual(error["error"]["details"]["holders"], current)

    def test_shell_release_reports_a_survivor(self) -> None:
        liveness = conversation_routes.run_mod.shell_liveness
        with mock.patch.object(liveness, "release", return_value=[4242]):
            status, _, error = self.release({
                "shell_id": 1,
                "holders": [{"pid": 4242, "start_ticks": 990}],
            })
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "SHELL_RELEASE_FAILED")
        self.assertEqual(error["error"]["details"]["pids"], [4242])

    def test_shell_release_validates_before_signalling(self) -> None:
        liveness = conversation_routes.run_mod.shell_liveness
        with mock.patch.object(liveness, "release") as release:
            for body, code in (
                ({"shell_id": 1, "holders": []}, "VALIDATION_ERROR"),
                ({"shell_id": 1, "holders": [{"pid": 1}]}, "VALIDATION_ERROR"),
                ({"shell_id": 99, "holders": [{"pid": 1, "start_ticks": 1}]},
                 "SHELL_NOT_LAUNCHABLE"),
                ({"shell_id": 3, "holders": [{"pid": 1, "start_ticks": 1}]},
                 "ADMIN_SHELL_CLI_ONLY"),
            ):
                with self.subTest(body=body):
                    status, _, error = self.release(body)
                    self.assertEqual(status, 422, error)
                    self.assertEqual(error["error"]["code"], code)
        release.assert_not_called()

    def test_admin_shell_create_is_cli_only_with_exact_commands(self) -> None:
        status, _, error = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 3, "harness": "codex"},
            key="admin-cli-only-create",
        )
        self.assertEqual(status, 422)
        self.assertEqual(error["error"]["code"], "ADMIN_SHELL_CLI_ONLY")
        self.assertIn(f"cd {self.root}", error["error"]["message"])
        self.assertIn("subfloor enter ADM1", error["error"]["message"])
        self.assertEqual(
            error["error"]["details"],
            {"shell_id": 3, "shortname": "ADM1", "repo_root": str(self.root)},
        )
        con = self.connect()
        try:
            count = con.execute(
                "SELECT COUNT(*) FROM conversations WHERE shell_id=3"
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(count, 0)

    def test_admin_shell_reopen_is_cli_only(self) -> None:
        con = self.connect()
        try:
            conversation_id = self.seed_conversation(
                con, number=901, shell_id=3, state="closed")
            con.commit()
        finally:
            con.close()
        status, _, error = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "hello admin"},
            key="admin-cli-only-reopen",
        )
        self.assertEqual(status, 422)
        self.assertEqual(error["error"]["code"], "ADMIN_SHELL_CLI_ONLY")
        con = self.connect()
        try:
            state = con.execute(
                "SELECT state FROM conversations WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(state, "closed")

    def test_creating_a_chat_closes_the_previous_idle_chat(self) -> None:
        first = self.create(key="first-chat", title="First")
        second = self.create(key="second-chat", title="Second")
        self.assertNotEqual(first["conversation_id"], second["conversation_id"])

        con = self.connect()
        try:
            rows = con.execute(
                "SELECT conversation_id,state,closed_at FROM conversations"
            ).fetchall()
            active = con.execute(
                "SELECT shell_id,chat_id,process_pid,process_start_ticks "
                "FROM active_shell_chats"
            ).fetchall()
        finally:
            con.close()
        by_id = {row["conversation_id"]: row for row in rows}
        self.assertEqual(by_id[first["conversation_id"]]["state"], "closed")
        self.assertIsNotNone(by_id[first["conversation_id"]]["closed_at"])
        self.assertEqual(by_id[second["conversation_id"]]["state"], "idle")
        self.assertEqual(
            [tuple(row) for row in active],
            [(1, second["conversation_id"], None, None)],
        )

    def test_close_failure_prevents_replacement_chat(self) -> None:
        first = self.create(key="close-failure-first")
        con = self.connect()
        con.executescript(
            "CREATE TRIGGER reject_active_close BEFORE UPDATE OF state "
            "ON conversations WHEN OLD.conversation_id="
            f"'{first['conversation_id']}' AND NEW.state='closed' "
            "BEGIN SELECT RAISE(ABORT,'close rejected'); END;"
        )
        con.close()

        status, _, error = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "title": "Never created"},
            key="close-failure-second",
        )

        self.assertEqual(status, 500, error)
        con = self.connect()
        durable = con.execute(
            "SELECT c.state,a.chat_id,"
            "(SELECT COUNT(*) FROM conversations) AS conversation_count "
            "FROM conversations c JOIN active_shell_chats a "
            "ON a.chat_id=c.conversation_id WHERE c.conversation_id=?",
            (first["conversation_id"],),
        ).fetchone()
        con.close()
        self.assertEqual(
            tuple(durable),
            ("idle", first["conversation_id"], 1),
        )

    def test_replacement_insert_failure_leaves_old_chat_closed(self) -> None:
        first = self.create(key="insert-failure-first")
        con = self.connect()
        con.executescript(
            "CREATE TRIGGER reject_replacement_insert BEFORE INSERT "
            "ON conversations WHEN NEW.creation_idempotency_key="
            "'insert-failure-second' BEGIN "
            "SELECT RAISE(ABORT,'replacement rejected'); END;"
        )
        con.close()

        status, _, error = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "title": "Rejected"},
            key="insert-failure-second",
        )

        self.assertEqual(status, 500, error)
        con = self.connect()
        old = con.execute(
            "SELECT state,closed_at FROM conversations WHERE conversation_id=?",
            (first["conversation_id"],),
        ).fetchone()
        active_count = con.execute(
            "SELECT COUNT(*) FROM active_shell_chats WHERE shell_id=1"
        ).fetchone()[0]
        replacement_count = con.execute(
            "SELECT COUNT(*) FROM conversations "
            "WHERE creation_idempotency_key='insert-failure-second'"
        ).fetchone()[0]
        con.close()
        self.assertEqual(old["state"], "closed")
        self.assertIsNotNone(old["closed_at"])
        self.assertEqual(active_count, 0)
        self.assertEqual(replacement_count, 0)

    def test_each_shell_may_keep_one_browser_chat_open(self) -> None:
        first = self.create(key="first-shell-chat", title="Dev")
        second = self.create(
            key="second-shell-chat",
            shell_id=2,
            title="Review",
        )

        con = self.connect()
        try:
            rows = con.execute(
                "SELECT conversation_id,shell_id,state FROM conversations "
                "ORDER BY shell_id"
            ).fetchall()
        finally:
            con.close()
        by_id = {row["conversation_id"]: row for row in rows}
        self.assertEqual(by_id[first["conversation_id"]]["state"], "idle")
        self.assertEqual(by_id[second["conversation_id"]]["state"], "idle")
        self.assertEqual(by_id[first["conversation_id"]]["shell_id"], 1)
        self.assertEqual(by_id[second["conversation_id"]]["shell_id"], 2)

    def test_creating_a_chat_refuses_while_the_open_turn_is_running(self) -> None:
        first = self.create(key="running-chat")
        con = self.connect()
        try:
            con.execute(
                "UPDATE conversations SET state='queued' "
                "WHERE conversation_id=?",
                (first["conversation_id"],),
            )
            con.commit()
        finally:
            con.close()

        status, _, error = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "title": "Second"},
            key="blocked-second-chat",
        )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "BROWSER_CHAT_BUSY")

    def test_close_repairs_running_state_without_a_live_run(self) -> None:
        first = self.create(key="running-close")
        con = self.connect()
        try:
            con.execute(
                "UPDATE conversations SET state='queued' "
                "WHERE conversation_id=?",
                (first["conversation_id"],),
            )
            con.execute(
                "UPDATE conversations SET state='running' "
                "WHERE conversation_id=?",
                (first["conversation_id"],),
            )
            con.commit()
        finally:
            con.close()

        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{first['conversation_id']}",
            body={"version": first["version"], "state": "closed"},
        )
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"], "closed")
        self.assertIsNone(closed["close_requested_at"])
        con = self.connect()
        try:
            row = con.execute(
                "SELECT state,closed_at FROM conversations "
                "WHERE conversation_id=?",
                (first["conversation_id"],),
            ).fetchone()
            events = con.execute(
                "SELECT event_type,payload FROM conversation_events "
                "WHERE conversation_id=? ORDER BY sequence",
                (first["conversation_id"],),
            ).fetchall()
        finally:
            con.close()
        self.assertEqual(row["state"], "closed")
        self.assertIsNotNone(row["closed_at"])
        self.assertEqual(events[-1]["event_type"], "conversation.closed")
        self.assertEqual(
            json.loads(events[-1]["payload"])["recovered_orphaned_state"],
            "running",
        )

    def test_close_cancels_every_queued_turn_before_releasing_ownership(self) -> None:
        conversation = self.create(key="queued-close")
        message_ids = []
        for number in range(2):
            status, _, accepted = self.request(
                "POST",
                f"/api/conversations/{conversation['conversation_id']}/messages",
                body={"text": f"queued {number}"},
                key=f"queued-close-{number}",
            )
            self.assertEqual(status, 202, accepted)
            message_ids.append(accepted["message"]["message_id"])
        _, _, latest = self.request(
            "GET",
            f"/api/conversations/{conversation['conversation_id']}",
        )

        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{conversation['conversation_id']}",
            body={"version": latest["version"], "state": "closed"},
        )

        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"], "closed")
        con = self.connect()
        try:
            messages = con.execute(
                "SELECT message_id,state,completed_at "
                "FROM conversation_messages WHERE conversation_id=? "
                "ORDER BY message_id",
                (conversation["conversation_id"],),
            ).fetchall()
            outbox = con.execute(
                "SELECT message_id,state,run_id FROM conversation_outbox "
                "WHERE conversation_id=? ORDER BY message_id",
                (conversation["conversation_id"],),
            ).fetchall()
            live_runs = con.execute(
                "SELECT COUNT(*) FROM conversation_runs "
                "WHERE conversation_id=? "
                "AND state IN ('leased','starting','running')",
                (conversation["conversation_id"],),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual([row["message_id"] for row in messages], message_ids)
        self.assertEqual([row["state"] for row in messages], ["cancelled", "cancelled"])
        self.assertTrue(all(row["completed_at"] for row in messages))
        self.assertEqual(
            [(row["message_id"], row["state"], row["run_id"]) for row in outbox],
            [(message_ids[0], "cancelled", None), (message_ids[1], "cancelled", None)],
        )
        self.assertEqual(live_runs, 0)

    def test_fnb_close_unlinks_active_run_immediately(self) -> None:
        conversation = self.create(key="active-close")
        message_ids = []
        for number in range(2):
            status, _, accepted = self.request(
                "POST",
                f"/api/conversations/{conversation['conversation_id']}/messages",
                body={"text": f"turn {number}"},
                key=f"active-close-{number}",
            )
            self.assertEqual(status, 202, accepted)
            message_ids.append(accepted["message"]["message_id"])
        store = conversation_broker.BrokerStore(self.db_path)
        run = store.claim_next("test-close")
        self.assertIsNotNone(run)
        _, _, latest = self.request(
            "GET",
            f"/api/conversations/{conversation['conversation_id']}",
        )

        with mock.patch.object(
            conversation_routes.conversation_broker,
            "interrupt_run",
            return_value=True,
        ) as interrupt:
            status, _, closing = self.request(
                "PATCH",
                f"/api/conversations/{conversation['conversation_id']}",
                body={"version": latest["version"], "state": "closed"},
            )

        self.assertEqual(status, 200, closing)
        self.assertEqual(closing["state"], "closed")
        self.assertIsNone(closing["close_requested_at"])
        interrupt.assert_not_called()

        con = self.connect()
        try:
            before_messages = con.execute(
                "SELECT message_id,state FROM conversation_messages "
                "WHERE conversation_id=? AND message_kind='prompt' "
                "ORDER BY message_id",
                (conversation["conversation_id"],),
            ).fetchall()
            before_outbox = con.execute(
                "SELECT message_id,state FROM conversation_outbox "
                "WHERE conversation_id=? ORDER BY message_id",
                (conversation["conversation_id"],),
            ).fetchall()
            request_events = con.execute(
                "SELECT event_type,run_id FROM conversation_events "
                "WHERE conversation_id=? AND event_type IN "
                "('conversation.close.requested','conversation.closed',"
                "'run.interrupt.requested') "
                "ORDER BY sequence",
                (conversation["conversation_id"],),
            ).fetchall()
            active_registry = con.execute(
                "SELECT COUNT(*) FROM active_shell_chats WHERE shell_id=1"
            ).fetchone()[0]
            run_state = con.execute(
                "SELECT state FROM conversation_runs WHERE run_id=?",
                (run.run_id,),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(
            [(row["message_id"], row["state"]) for row in before_messages],
            [(message_ids[0], "running"), (message_ids[1], "cancelled")],
        )
        self.assertEqual(
            [(row["message_id"], row["state"]) for row in before_outbox],
            [(message_ids[0], "dispatched"), (message_ids[1], "cancelled")],
        )
        self.assertEqual(
            [(row["event_type"], row["run_id"]) for row in request_events],
            [
                ("conversation.close.requested", run.run_id),
                ("conversation.closed", run.run_id),
            ],
        )
        self.assertEqual(active_registry, 0)
        self.assertEqual(run_state, "leased")

        self.assertTrue(
            store.finish_run(
                run.run_id,
                "cancelled",
                event_type="run.interrupted",
                payload={"outcome": "cancelled"},
            )
        )
        _, _, closed = self.request(
            "GET",
            f"/api/conversations/{conversation['conversation_id']}",
        )
        self.assertEqual(closed["state"], "closed")
        self.assertIsNone(closed["close_requested_at"])
        con = self.connect()
        try:
            final_messages = con.execute(
                "SELECT message_id,state FROM conversation_messages "
                "WHERE conversation_id=? AND message_kind='prompt' "
                "ORDER BY message_id",
                (conversation["conversation_id"],),
            ).fetchall()
            final_events = con.execute(
                "SELECT event_type FROM conversation_events "
                "WHERE conversation_id=? ORDER BY sequence",
                (conversation["conversation_id"],),
            ).fetchall()
        finally:
            con.close()
        self.assertEqual(
            [(row["message_id"], row["state"]) for row in final_messages],
            [(message_ids[0], "cancelled"), (message_ids[1], "cancelled")],
        )
        self.assertEqual(
            [row["event_type"] for row in final_events][-3:],
            [
                "conversation.close.requested",
                "conversation.closed",
                "run.interrupted",
            ],
        )

    def test_opencode_harness_default_and_exact_model_bind_live_native(self) -> None:
        with mock.patch.object(
            conversation_routes.run_mod,
            "flavor_defaults",
            return_value={
                "dev": {
                    "default_harness": "opencode",
                    "models": {},
                }
            },
        ):
            status, _, error = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "opencode"},
                key="opencode-no-model",
            )
        self.assertEqual(status, 201, error)
        self.assertEqual(error["route"]["control_state"], "harness-default")
        self.assertIsNone(error["route"]["model"])
        self.assertIsNone(error["route"]["effort"])

        with self.connect() as con:
            self.seed_controlled_route(con, "opencode", "openai/gpt-connected")

        status, _, created = self.request(
            "POST",
            "/api/conversations",
            body={
                "shell_id": 1,
                "harness": "opencode",
                "model": "openai/gpt-connected",
            },
            key="opencode-exact-model",
        )
        self.assertEqual(status, 201, created)
        self.assertEqual(created["route"]["model"], "openai/gpt-connected")
        self.assertIsNone(created["route"]["effort"])
        self.assertEqual(created["route"]["contract_version"], 3)
        self.assertEqual(created["route"]["control_state"], "controlled")
        self.assertIsNone(created["route"]["native_variant_id"])
        self.assertIsNone(created["route"]["native_option_id"])

    def test_live_native_conversation_preserves_exact_option_and_missing_writes_nothing(
        self,
    ) -> None:
        selector = "ollama-cloud/glm-5.2"
        evidence = self.controlled_evidence("opencode", selector)
        evidence["advertised_options_by_model"] = {
            selector: ["MAX.Future", "low"]
        }
        with mock.patch.object(
            conversation_routes.model_catalog,
            "controlled_route_evidence",
            return_value=evidence,
        ):
            status, _, created = self.request(
                "POST",
                "/api/conversations",
                body={
                    "shell_id": 1,
                    "harness": "opencode",
                    "model": selector,
                    "effort": "MAX.Future",
                },
                key="opencode-exact-native-option",
            )

        self.assertEqual(status, 201, created)
        self.assertEqual(created["route"]["contract_version"], 3)
        self.assertEqual(created["route"]["model"], selector)
        self.assertEqual(created["route"]["effort"], "MAX.Future")
        self.assertEqual(created["route"]["native_option_id"], "MAX.Future")
        with self.connect() as con:
            before = con.execute(
                "SELECT COUNT(*) FROM conversations"
            ).fetchone()[0]

        missing = self.controlled_evidence("opencode", selector)
        missing["advertised_options_by_model"] = {selector: ["low"]}
        with mock.patch.object(
            conversation_routes.model_catalog,
            "controlled_route_evidence",
            return_value=missing,
        ):
            status, _, refused = self.request(
                "POST",
                "/api/conversations",
                body={
                    "shell_id": 2,
                    "harness": "opencode",
                    "model": selector,
                    "effort": "MAX.Future",
                },
                key="opencode-missing-native-option",
            )

        self.assertEqual(status, 422, refused)
        self.assertEqual(refused["error"]["code"], "native_route_unavailable")
        self.assertEqual(
            refused["error"]["details"]["current_option_ids"], ["low"]
        )
        with self.connect() as con:
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],
                before,
            )

    def test_kimi_create_binds_typed_harness_default_without_catalogue(
        self,
    ) -> None:
        with mock.patch.object(
            conversation_routes.run_mod,
            "flavor_defaults",
            return_value={
                "dev": {
                    "default_harness": "kimi",
                    "models": {},
                }
            },
        ):
            status, _, error = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "kimi"},
                key="kimi-unresolved-model",
            )
        self.assertEqual(status, 201, error)
        self.assertEqual(error["route"]["contract_version"], 2)
        self.assertEqual(error["route"]["control_state"], "harness-default")
        self.assertIsNone(error["route"]["model"])
        self.assertIsNone(error["route"]["effort"])
        with closing(self.connect()) as con:
            self.assertEqual(
                con.execute("SELECT COUNT(*) FROM conversations").fetchone()[0],
                1,
            )

    def test_harness_default_first_prompt_dispatches_without_route_defaults(
        self,
    ) -> None:
        status, _, created = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "kimi", "model": None},
            key="kimi-native-default-dispatch",
        )
        self.assertEqual(status, 201, created)
        conversation_id = created["conversation_id"]
        status, _, accepted = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "dispatch without defaults"},
            key="kimi-native-default-message",
        )
        self.assertEqual(status, 202, accepted)
        with self.connect() as con:
            con.execute(
                "INSERT INTO shell_memory_archives "
                "(archive_id,shell_id,session_id,date) "
                "VALUES (42,1,'native-default-session','2026-08-17')"
            )

        prepared_calls = []
        dispatched_contexts = []

        def prepare(**kwargs):
            prepared_calls.append(kwargs)
            binding = kwargs["route_binding"]
            self.assertEqual(
                kwargs["binding_digest"],
                conversation_broker.route_transport.route_bindings.digest_json(
                    binding
                ),
            )
            self.assertEqual(binding["control_state"], "harness-default")
            self.assertEqual(binding["transport"], "native-default")
            self.assertIsNone(binding["requested_model"])
            self.assertIsNone(binding["effective_effort"])
            return SimpleNamespace(
                cwd=str(self.root / ".sc-worktrees" / "dev"),
                archive_id=42,
                harness="kimi",
                model=None,
                effort=None,
                env={"SC_HARNESS": "kimi"},
            )

        class DeterministicAdapter:
            def start(adapter_self, context, message):
                dispatched_contexts.append(context)
                self.assertEqual(message, "dispatch without defaults")
                return NativeTurn(
                    harness="kimi",
                    session_ref="native-default-session",
                    run_ref="native-default-run",
                    worktree=context.checked_worktree(),
                )

            def stream(adapter_self, _turn):
                yield NormalizedEvent("run.completed", {"status": "completed"})

            def close(adapter_self):
                pass

        preparer = conversation_launch.ConversationLaunchPreparer(
            self.db_path,
            prepare_launch=prepare,
            liveness=lambda: {"supported": True, "processes": []},
        )
        broker = conversation_broker.ConversationBroker(
            self.db_path,
            adapter_factory=lambda _harness: DeterministicAdapter(),
            launch_preparer=preparer,
            owner="native-default-test-broker",
            heartbeat_seconds=60,
            recovery_seconds=60,
        )
        broker.start()
        self.addCleanup(broker.join, 2)
        self.addCleanup(broker.stop)
        self.assertTrue(broker.wait_started())
        broker.notify()

        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            with closing(self.connect()) as con:
                row = con.execute(
                    "SELECT state,error_code FROM conversation_runs "
                    "WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()
            if row is not None and row["state"] == "succeeded":
                break
            time.sleep(0.01)
        else:
            self.fail("Harness-default prompt did not dispatch successfully")

        broker.stop()
        broker.join(2)
        self.assertFalse(broker.is_alive())
        self.assertEqual(len(prepared_calls), 1)
        self.assertEqual(len(dispatched_contexts), 1)
        context = dispatched_contexts[0]
        self.assertIsNone(context.model)
        self.assertIsNone(context.effort)
        self.assertEqual(context.route_binding["control_state"], "harness-default")
        self.assertRegex(context.binding_digest, r"^[0-9a-f]{64}$")
        with closing(self.connect()) as con:
            run = con.execute(
                "SELECT state,error_code,error_detail FROM conversation_runs "
                "WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            run_count = con.execute(
                "SELECT COUNT(*) FROM conversation_runs WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
        self.assertEqual(tuple(run), ("succeeded", None, None))
        self.assertEqual(run_count, 1)

    def test_create_is_idempotent_and_never_exposes_native_identity(self) -> None:
        first = self.create(title="API")
        second = self.create(title="API")
        self.assertEqual(first, second)
        self.assertNotIn("worktree", first)
        self.assertNotIn("harness_session_ref", json.dumps(first))
        self.assertNotIn("mode", first)
        self.assertEqual(first["route"]["harness"], "codex")
        self.assertEqual(first["route"]["contract_version"], 2)
        self.assertEqual(first["route"]["control_state"], "controlled")
        self.assertFalse(first["route"]["legacy"])
        self.assertRegex(first["route"]["binding_digest"], r"^[0-9a-f]{64}$")

        status, _, error = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "title": "different"},
            key="create-1",
        )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "CONVERSATION_IDEMPOTENCY_CONFLICT")

        con = self.connect()
        event = con.execute(
            "SELECT sequence,event_type FROM conversation_events"
        ).fetchone()
        count = con.execute("SELECT COUNT(*) FROM conversations").fetchone()[0]
        con.close()
        self.assertEqual(count, 1)
        self.assertEqual(tuple(event), (1, "conversation.created"))

    def test_no_projection_carries_the_worktree(self) -> None:
        """The browser learns no host directory from create, detail or list:
        relative links resolve on the server, per click (flag #903)."""
        created = self.create(key="no-worktree")
        worktree = str(self.root / ".sc-worktrees" / "dev")
        status, _, detail = self.request(
            "GET", f"/api/conversations/{created['conversation_id']}")
        self.assertEqual(status, 200, detail)
        status, _, page = self.request("GET", "/api/conversations?limit=100")
        self.assertEqual(status, 200, page)
        for body in (created, detail, page):
            self.assertNotIn("worktree", json.dumps(body))
            self.assertNotIn(worktree, json.dumps(body))

    def relative_file(self, conversation_id: str, encoded: str, extra=None, method="GET"):
        """`relative_file_target` for `/file/<encoded>`: `(worktree, parts)`
        or `(status, headers, json)` for a refusal."""
        result = conversation_routes.relative_file_target(
            method, f"/api/conversations/{conversation_id}/file/{encoded}",
            self.headers(extra=extra))
        if isinstance(result[0], int):
            status, headers, body = result
            return status, dict(headers), json.loads(body)
        return result

    def test_relative_file_links_resolve_inside_the_owned_worktree(self) -> None:
        """`/file/<path>` names the chat's stored worktree and safe relative
        components for server.py to open; the request never chooses a root."""
        conversation_id = self.create(key="relative-file")["conversation_id"]
        worktree = str(self.root / ".sc-worktrees" / "dev")
        cases = {
            "shared/Team%20Review/Team%20Review.html":
                ["shared", "Team Review", "Team Review.html"],
            "shared/shot.png": ["shared", "shot.png"],
            "out/chart.png": ["out", "chart.png"],
            "report.html": ["report.html"],
            "shared%2Fa.html": ["shared", "a.html"],
        }
        for encoded, parts in cases.items():
            with self.subTest(encoded=encoded):
                self.assertEqual(self.relative_file(conversation_id, encoded),
                                 (worktree, parts))
        for bad in ("%2Fetc%2Fpasswd.html", "..%2Fx.html", "%2E%2E/x.html",
                    "shared/%2E%2E/%2E%2E/x.html", "a//b.html", "a/%2E/b.html",
                    "a%5Cb.html", "a%00.html", "https:%2F%2Fexample.com/x.html",
                    "x" * 1100 + ".html"):
            with self.subTest(bad=bad[:40]):
                status, _, error = self.relative_file(conversation_id, bad)
                self.assertEqual(status, 422, error)
                self.assertEqual(error["error"]["code"], "SOURCE_PATH_INVALID")
                self.assertNotIn(str(self.root), json.dumps(error))
        status, _, error = self.relative_file(conversation_id, "a.html", method="POST")
        self.assertEqual(status, 405, error)

    def test_relative_lookups_are_owner_only_and_disclose_nothing(self) -> None:
        foreign_worktree = str(self.root / ".sc-worktrees" / "someone-else")
        with closing(self.connect()) as con:
            foreign_id = self.seed_conversation(
                con, number=882, shell_id=2, owner_user_id=2, state="idle",
                worktree=foreign_worktree)
            con.commit()
        missing_id = "cv_" + "e" * 32
        bodies = []
        for conversation_id in (foreign_id, missing_id):
            with self.subTest(conversation=conversation_id, route="file"):
                status, _, error = self.relative_file(conversation_id, "shared/a.html")
                self.assertEqual(status, 404, error)
                self.assertEqual(error["error"]["code"], "CONVERSATION_NOT_FOUND")
                bodies.append(json.dumps(error))
            with self.subTest(conversation=conversation_id, route="source"):
                status, _, error = self.request(
                    "GET", f"/api/conversations/{conversation_id}/source?relative=src/a.py")
                self.assertEqual(status, 404, error)
                self.assertEqual(error["error"]["code"], "CONVERSATION_NOT_FOUND")
                bodies.append(json.dumps(error))
        self.assertEqual(len(set(bodies)), 1)  # a foreign chat reads as a missing one
        self.assertNotIn(foreign_worktree, bodies[0])
        status, _, page = self.request("GET", "/api/conversations?shell_id=2&limit=100")
        self.assertEqual(status, 200, page)
        self.assertNotIn(foreign_id, json.dumps(page))
        own = self.create(key="own-relative")["conversation_id"]
        for extra, code in (({"Cookie": ""}, 401),
                            ({"Authorization": "Bearer shell-token"}, 403),
                            ({"Host": "evil.example"}, 403)):
            with self.subTest(extra=extra):
                status, _, _ = self.relative_file(own, "shared/a.html", extra=extra)
                self.assertEqual(status, code)

    def test_source_opens_a_relative_citation_inside_the_worktree(self) -> None:
        conversation_id = self.create(key="relative-source")["conversation_id"]
        worktree = self.root / ".sc-worktrees" / "dev"
        source = worktree / "my dir" / "example.py"
        source.parent.mkdir()
        source.write_text("first\nsecond\n")
        base = f"/api/conversations/{conversation_id}/source?relative="
        for relative in ("my dir/example.py", "./my dir/example.py"):
            with self.subTest(relative=relative):
                status, _, payload = self.request("GET", base + quote(relative, safe=""))
                self.assertEqual(status, 200, payload)
                self.assertEqual(payload["relative_path"], "my dir/example.py")
                self.assertEqual(payload["content"], "first\nsecond\n")
        outside = self.root / "outside.py"
        outside.write_text("secret")
        (worktree / "out-link.py").symlink_to(outside)
        status, _, error = self.request("GET", base + "out-link.py")
        self.assertEqual(status, 403, error)
        self.assertNotIn("secret", json.dumps(error))
        for bad in ("../outside.py", "/etc/hosts", ""):
            status, _, error = self.request("GET", base + quote(bad, safe=""))
            self.assertEqual(status, 422, error)
        # The absolute contract is unchanged.
        status, _, payload = self.request(
            "GET", f"/api/conversations/{conversation_id}/source?path="
            + quote(str(source), safe=""))
        self.assertEqual(status, 200, payload)

    def test_source_fails_closed_when_the_recorded_worktree_is_replaced(self) -> None:
        """Creation records the canonical worktree. If that directory, or one
        above it, is later replaced by a symlink to another checkout, the
        recorded path stays the authority: citations fail closed instead of
        reading the other checkout's bytes, and nothing names a path."""
        conversation_id = self.create(key="replaced-source")["conversation_id"]
        checkouts = self.root / ".sc-worktrees"
        worktree = checkouts / "dev"
        (worktree / "shared").mkdir()
        (worktree / "shared" / "wt.py").write_text("OWN BYTES\n")
        sibling = self.root / "sibling-checkouts"
        (sibling / "dev" / "shared").mkdir(parents=True)
        (sibling / "dev" / "shared" / "wt.py").write_text("FOREIGN BYTES\n")
        base = f"/api/conversations/{conversation_id}/source"
        requests = {
            "relative": base + "?relative=shared%2Fwt.py",
            "absolute": base + "?path=" + quote(str(worktree / "shared" / "wt.py"), safe=""),
        }

        def read_all(expect_status):
            for label, path in requests.items():
                with self.subTest(label=label, expect=expect_status):
                    status, _, payload = self.request("GET", path)
                    self.assertEqual(status, expect_status, payload)
                    text = json.dumps(payload)
                    self.assertNotIn("FOREIGN", text)
                    if expect_status == 200:
                        self.assertEqual(payload["content"], "OWN BYTES\n")
                    else:
                        self.assertEqual(payload["error"]["code"], "SOURCE_OUTSIDE_WORKTREE")
                        self.assertNotIn(str(self.root), text)

        read_all(200)
        # The worktree itself replaced by a link to another checkout.
        worktree.rename(checkouts / "dev-saved")
        worktree.symlink_to(sibling / "dev", target_is_directory=True)
        read_all(403)
        worktree.unlink()
        (checkouts / "dev-saved").rename(worktree)
        read_all(200)
        # A directory above it replaced the same way.
        checkouts.rename(self.root / "checkouts-saved")
        checkouts.symlink_to(sibling, target_is_directory=True)
        read_all(403)
        checkouts.unlink()
        (self.root / "checkouts-saved").rename(checkouts)
        read_all(200)

    def test_a_project_root_chat_cites_relatively_only_outside_other_checkouts(self) -> None:
        """A chat whose recorded worktree is the project root resolves
        relative citations there, but not into `.sc-worktrees/` (another
        chat's checkout), matching relative media links. Its absolute
        `path=` citations keep their existing reach."""
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con, number=883, shell_id=2, state="closed", worktree=str(self.root))
            con.commit()
        (self.root / "docs").mkdir()
        (self.root / "docs" / "guide.py").write_text("GUIDE\n")
        other = self.root / ".sc-worktrees" / "other"
        other.mkdir(parents=True)
        (other / "x.py").write_text("OTHER CHECKOUT\n")
        (self.root / "docs" / "linked.py").symlink_to(other / "x.py")
        (self.root / "alias").symlink_to(self.root / ".sc-worktrees")
        # An internal directory alias stays valid (a final symlink never was).
        (self.root / "docs-alias").symlink_to(self.root / "docs")
        base = f"/api/conversations/{conversation_id}/source"

        def cites(relative):
            return self.request("GET", base + "?relative=" + quote(relative, safe=""))

        for relative in ("docs/guide.py", "docs-alias/guide.py"):
            status, _, payload = cites(relative)
            self.assertEqual((status, payload.get("content")), (200, "GUIDE\n"))
        cases = (".sc-worktrees/other/x.py", "docs/linked.py", "alias/other/x.py")
        for container in ("real", "relocated"):
            if container == "relocated":
                # The container moved and left behind as a symlink.
                (self.root / ".sc-worktrees").rename(self.root / "moved")
                (self.root / ".sc-worktrees").symlink_to(self.root / "moved")
                cases += ("moved/other/x.py",)
            for relative in cases:
                with self.subTest(relative=relative, container=container):
                    status, _, error = cites(relative)
                    self.assertEqual(status, 403, error)
                    self.assertNotIn("OTHER CHECKOUT", json.dumps(error))
                    self.assertNotIn(str(self.root), json.dumps(error))
        status, _, payload = cites("docs/guide.py")
        self.assertEqual((status, payload.get("content")), (200, "GUIDE\n"))
        # Absolute citations keep their existing reach.
        status, _, payload = self.request(
            "GET", base + "?path=" + quote(str(self.root / "moved" / "other" / "x.py"), safe=""))
        self.assertEqual((status, payload.get("content")), (200, "OTHER CHECKOUT\n"))
        # The media route refuses the container by name before resolving.
        status, _, error = self.relative_file(conversation_id, ".sc-worktrees/other/x.html")
        self.assertEqual((status, error["error"]["code"]), (403, "SOURCE_OUTSIDE_WORKTREE"))

    def test_source_reads_only_regular_utf8_files_inside_conversation_worktree(
        self,
    ) -> None:
        conversation_id = self.create(key="source-reader")["conversation_id"]
        worktree = self.root / ".sc-worktrees" / "dev"
        source = worktree / "src" / "example.py"
        source.parent.mkdir()
        source.write_text("first\nsecond\n")

        status, _, payload = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/source?path="
            f"{quote(str(source), safe='')}",
        )
        self.assertEqual(status, 200, payload)
        self.assertEqual(payload["relative_path"], "src/example.py")
        self.assertEqual(payload["content"], "first\nsecond\n")
        self.assertEqual(payload["bytes"], len(b"first\nsecond\n"))

        outside = self.root / "outside.txt"
        outside.write_text("secret")
        status, _, error = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/source?path="
            f"{quote(str(outside), safe='')}",
        )
        self.assertEqual(status, 403, error)
        self.assertEqual(error["error"]["code"], "SOURCE_OUTSIDE_WORKTREE")

        link = worktree / "outside-link"
        link.symlink_to(outside)
        status, _, error = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/source?path="
            f"{quote(str(link), safe='')}",
        )
        self.assertEqual(status, 403, error)
        self.assertEqual(error["error"]["code"], "SOURCE_OUTSIDE_WORKTREE")

    def test_source_rejects_invalid_binary_and_oversized_inputs(self) -> None:
        conversation_id = self.create(key="source-validation")["conversation_id"]
        worktree = self.root / ".sc-worktrees" / "dev"

        status, _, error = self.request(
            "GET", f"/api/conversations/{conversation_id}/source?path=relative.py"
        )
        self.assertEqual(status, 422, error)
        self.assertEqual(error["error"]["code"], "SOURCE_PATH_INVALID")

        binary = worktree / "binary.dat"
        binary.write_bytes(b"text\0data")
        status, _, error = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/source?path="
            f"{quote(str(binary), safe='')}",
        )
        self.assertEqual(status, 415, error)
        self.assertEqual(error["error"]["code"], "SOURCE_NOT_TEXT")

        large = worktree / "large.txt"
        large.write_bytes(b"x" * (conversation_routes.SOURCE_MAX_BYTES + 1))
        status, _, error = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/source?path="
            f"{quote(str(large), safe='')}",
        )
        self.assertEqual(status, 413, error)
        self.assertEqual(error["error"]["code"], "SOURCE_TOO_LARGE")

    def upload(self, conversation_id: str, raw: bytes, name: str = ""):
        return decoded(
            conversation_routes.handle(
                "POST",
                f"/api/conversations/{conversation_id}/uploads"
                + (f"?name={quote(name)}" if name else ""),
                self.headers(extra={"Content-Type": "image/png"}),
                raw,
            )
        )

    def request_upload_twice(self, conversation_id: str, raw: bytes):
        first = self.upload(conversation_id, raw)
        second = self.upload(conversation_id, raw)
        self.assertEqual(first[2], second[2])
        return second

    def test_upload_stores_image_under_shared_and_returns_its_path(
        self,
    ) -> None:
        conversation_id = self.create(key="upload")["conversation_id"]
        png = b"\x89PNG\r\n\x1a\n" + b"pixels"

        status, _, payload = self.request_upload_twice(conversation_id, png)
        path = Path(payload["path"])
        self.assertEqual(status, 201, payload)
        self.assertEqual(
            path.parent, self.root / "shared" / "chat-uploads" / conversation_id
        )
        self.assertEqual(path.suffix, ".png")
        self.assertEqual(path.read_bytes(), png)
        self.assertEqual(payload["bytes"], len(png))
        self.assertEqual(list(path.parent.iterdir()), [path])

        webp = b"RIFF\0\0\0\0WEBPVP8 "
        status, _, payload = self.upload(conversation_id, webp)
        self.assertEqual(status, 201, payload)
        self.assertEqual(Path(payload["path"]).suffix, ".webp")
        self.assertEqual(payload["kind"], "image")

    def test_upload_stores_documents_under_their_sanitized_names(self) -> None:
        conversation_id = self.create(key="upload-docs")["conversation_id"]
        pdf = b"%PDF-1.7\n%body"

        status, _, payload = self.upload(conversation_id, pdf, "Q3 budget (v2).PDF")
        path = Path(payload["path"])
        self.assertEqual(status, 201, payload)
        self.assertEqual(payload["kind"], "document")
        self.assertEqual(path.parent.name, conversation_id)
        self.assertTrue(path.name.endswith("-Q3-budget-v2.pdf"), path.name)
        self.assertEqual(path.read_bytes(), pdf)

        for extension, part in (
            ("docx", "word/document.xml"),
            ("xlsx", "xl/workbook.xml"),
            ("pptx", "ppt/presentation.xml"),
        ):
            buffer = io.BytesIO()
            with zipfile.ZipFile(buffer, "w") as package:
                package.writestr("[Content_Types].xml", "<Types/>")
                package.writestr(part, "<x/>")
            status, _, payload = self.upload(
                conversation_id, buffer.getvalue(), f"report.{extension}"
            )
            self.assertEqual(status, 201, payload)
            self.assertEqual(payload["extension"], extension)

        status, _, payload = self.upload(conversation_id, b"a,b\n1,2\n", "data.csv")
        self.assertEqual(status, 201, payload)
        self.assertEqual(Path(payload["path"]).suffix, ".csv")

        # A name the sanitizer empties still stores, under the hash alone.
        status, _, payload = self.upload(conversation_id, b"notes", "../???.txt")
        self.assertEqual(status, 201, payload)
        self.assertEqual(Path(payload["path"]).parent.name, conversation_id)

    def test_upload_rejects_documents_whose_content_contradicts_the_name(
        self,
    ) -> None:
        conversation_id = self.create(key="upload-doc-mismatch")["conversation_id"]
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as package:
            package.writestr("xl/workbook.xml", "<x/>")
        workbook = buffer.getvalue()

        for raw, name in (
            (b"MZ\x90\x00", "tool.exe"),
            (b"MZ\x90\x00", "renamed.pdf"),
            (workbook, "not-a-word-doc.docx"),
            (b"PK\x03\x04broken", "broken.xlsx"),
            (b"text\0with-nul", "binary.txt"),
            (b"\xff\xfe\x00bad", "latin.csv"),
            (b"<svg></svg>", ""),
        ):
            status, _, error = self.upload(conversation_id, raw, name)
            self.assertEqual(status, 415, (name, error))
            self.assertEqual(error["error"]["code"], "UPLOAD_UNSUPPORTED_TYPE")
        self.assertIn("pdf", error["error"]["details"]["allowed_extensions"])

    def test_upload_rejects_non_images_oversize_and_unknown_chats(self) -> None:
        conversation_id = self.create(key="upload-validation")["conversation_id"]

        status, _, error = self.upload(conversation_id, b"<svg></svg>")
        self.assertEqual(status, 415, error)
        self.assertEqual(error["error"]["code"], "UPLOAD_UNSUPPORTED_TYPE")

        with mock.patch.object(conversation_routes, "UPLOAD_MAX_BYTES", 8):
            status, _, error = self.upload(conversation_id, b"\xff\xd8\xff" + b"x" * 8)
        self.assertEqual(status, 413, error)
        self.assertEqual(error["error"]["code"], "UPLOAD_TOO_LARGE")

        status, _, error = self.upload("cv_" + "0" * 32, b"GIF89a")
        self.assertEqual(status, 404, error)
        self.assertFalse((self.root / "shared" / "chat-uploads").exists())

        status, _, error = decoded(
            conversation_routes.handle(
                "POST",
                f"/api/conversations/{conversation_id}/uploads",
                self.headers(extra={"Origin": "https://evil.example"}),
                b"GIF89a",
            )
        )
        self.assertEqual(status, 403, error)
        self.assertEqual(error["error"]["code"], "NOT_SAME_ORIGIN")

    def test_closing_a_chat_removes_its_uploads(self) -> None:
        first = self.create(key="upload-close-first")
        _, _, kept = self.upload(first["conversation_id"], b"GIF89a-first")
        stray = self.root / "shared" / "chat-uploads" / ("cv_" + "f" * 32)
        stray.mkdir()

        second = self.create(key="upload-close-second")
        self.assertFalse(Path(kept["path"]).exists())
        self.assertFalse(stray.exists())

        _, _, uploaded = self.upload(second["conversation_id"], b"GIF89a-second")
        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{second['conversation_id']}",
            body={"version": second["version"], "state": "closed"},
        )
        self.assertEqual(status, 200, closed)
        self.assertFalse(Path(uploaded["path"]).parent.exists())

        # A send to a closed chat reopens it, so uploading into one is kept.
        status, _, reupload = self.upload(second["conversation_id"], b"GIF89a-again")
        self.assertEqual(status, 201, reupload)
        self.assertTrue(Path(reupload["path"]).exists())

    def test_browser_create_accepts_aged_stale_route_without_refresh(self) -> None:
        with self.connect() as con:
            con.execute(
                "UPDATE model_routes SET stale=1,last_error='older than 7 days',"
                "last_seen_at='2026-01-01T00:00:00+00:00'"
            )
            con.execute(
                "UPDATE model_catalog_generations SET completed_at='2026-01-01T00:00:00+00:00'"
            )
        created = self.create(key="aged-stale-create")
        self.assertEqual(created["route"]["effort"], "high")
        with self.connect() as con:
            self.assertEqual(tuple(con.execute(
                "SELECT stale,last_error FROM model_routes WHERE harness='codex'"
            ).fetchone()), (0, None))

    def test_browser_dispatch_rejects_effort_removed_after_creation(self) -> None:
        from conversation_adapters import AdapterError, CodexAdapter, ConversationContext
        from route_bindings import digest_json
        created = self.create(key="removed-effort-dispatch")
        with self.connect() as con:
            row = con.execute("SELECT * FROM conversations WHERE conversation_id=?",
                              (created["conversation_id"],)).fetchone()
            binding = json.loads(row["route_binding"])
            context = ConversationContext(
                worktree=Path(row["worktree"]), model=row["model"], effort=row["effort"],
                route_binding=binding, binding_digest=digest_json(binding),
            )
        self.assertEqual(binding["requested_effort"], "high")
        live = {**self.controlled_evidence("codex", binding["requested_model"]),
                "advertised_options_by_model": {binding["requested_model"]: ["low"]}}
        rpc = mock.Mock()
        with mock.patch.object(conversation_routes.model_catalog, "controlled_route_evidence",
                               return_value=live), self.assertRaises(AdapterError) as raised:
            CodexAdapter(rpc=rpc).start(context, "do not dispatch high")
        self.assertEqual(raised.exception.code, "route_unavailable")
        rpc.request.assert_not_called()

    def test_browser_registration_rollback_discards_live_evidence(self) -> None:
        catalog = conversation_routes.model_catalog
        with self.connect() as con:
            before = dict(con.execute(
                "SELECT * FROM model_routes WHERE harness='codex'"
            ).fetchone())
        status = self.runtime_status("codex")
        entry = catalog._entry(
            before["selector"], source="codex-cache", availability="available",
            supported_efforts=["low"], cli_version=status["version"],
        )
        evidence = catalog._entry_evidence("codex", entry, status)
        live = {**self.controlled_evidence("codex", before["selector"]),
                "source_fingerprint": evidence["source_fingerprint"],
                "route_evidence": evidence}

        staged = []

        def fail_registration(con, *_args):
            staged.append((con.in_transaction, dict(con.execute(
                "SELECT * FROM model_routes WHERE harness='codex'"
            ).fetchone())))
            raise RuntimeError("registration failed after evidence staging")

        with mock.patch.object(catalog, "controlled_route_evidence", return_value=live), \
             mock.patch.object(conversation_routes.active_chat_registry, "register",
                               side_effect=fail_registration) as register:
            code, _, result = self.request(
                "POST", "/api/conversations", key="evidence-rollback",
                body={"shell_id": 1, "harness": "codex", "effort": "low"},
            )
        register.assert_called_once()
        self.assertEqual(code, 500, result)
        self.assertTrue(staged[0][0])
        self.assertEqual(staged[0][1]["source_fingerprint"], evidence["source_fingerprint"])
        self.assertEqual(json.loads(staged[0][1]["supported_efforts"]), ["low"])
        with self.connect() as con:
            self.assertEqual(dict(con.execute(
                "SELECT * FROM model_routes WHERE harness='codex'"
            ).fetchone()), before)
            self.assertEqual(con.execute("SELECT count(*) FROM conversations").fetchone()[0], 0)

    def test_controlled_replay_uses_stored_binding_after_catalogue_drift(self) -> None:
        first = self.create(key="controlled-replay")
        with self.connect() as con:
            con.execute("UPDATE model_routes SET stale=1")
        with mock.patch.object(
            conversation_routes.model_catalog,
            "harness_runtime_status",
            side_effect=AssertionError("replay must not probe today's runtime"),
        ) as runtime_probe:
            status, _, replay = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "codex", "effort": " HIGH "},
                key="controlled-replay",
            )
        self.assertEqual(status, 201, replay)
        self.assertEqual(replay, first)
        runtime_probe.assert_not_called()

    def test_explicit_model_omission_means_high_on_replay(self) -> None:
        with self.connect() as con:
            model = con.execute(
                "SELECT model FROM flavor_defaults "
                "WHERE flavor='dev' AND harness='codex'"
            ).fetchone()[0]
        status, _, first = self.request(
            "POST", "/api/conversations",
            body={"shell_id": 1, "harness": "codex",
                  "model": model, "effort": "low"},
            key="explicit-low",
        )
        self.assertEqual(status, 201, first)
        self.assertEqual(first["route"]["effort"], "low")

        status, _, error = self.request(
            "POST", "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "model": model},
            key="explicit-low",
        )
        self.assertEqual(status, 409, error)
        self.assertEqual(
            error["error"]["code"], "CONVERSATION_IDEMPOTENCY_CONFLICT")

    def test_harness_default_null_replay_and_nonnull_refusal(self) -> None:
        body = {"shell_id": 1, "harness": "kimi", "model": None}
        status, _, first = self.request(
            "POST", "/api/conversations", body=body, key="default-replay",
        )
        self.assertEqual(status, 201, first)
        self.assertEqual(first["route"]["control_state"], "harness-default")

        status, _, replay = self.request(
            "POST", "/api/conversations",
            body={**body, "effort": None}, key="default-replay",
        )
        self.assertEqual(status, 201, replay)
        self.assertEqual(replay, first)

        status, _, error = self.request(
            "POST", "/api/conversations",
            body={**body, "effort": "high"}, key="default-replay",
        )
        self.assertEqual(status, 422, error)
        self.assertEqual(
            error["error"]["code"], "unsupported_thinking_level")
        with self.connect() as con:
            rows = con.execute(
                "SELECT route_contract_version,route_binding,model,effort "
                "FROM conversations WHERE creation_idempotency_key=?",
                ("default-replay",),
            ).fetchall()
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["route_contract_version"], rows[0]["model"],
                          rows[0]["effort"]), (2, None, None))
        self.assertEqual(
            json.loads(rows[0]["route_binding"])["control_state"],
            "harness-default",
        )

    def test_unsupported_controlled_effort_persists_no_conversation(self) -> None:
        status, _, error = self.request(
            "POST", "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "effort": "max"},
            key="unsupported-effort",
        )
        self.assertEqual(status, 422, error)
        self.assertEqual(
            error["error"]["code"], "unsupported_thinking_level")
        with self.connect() as con:
            self.assertEqual(
                con.execute(
                    "SELECT COUNT(*) FROM conversations "
                    "WHERE creation_idempotency_key='unsupported-effort'"
                ).fetchone()[0],
                0,
            )

    def test_model_default_binds_route_with_no_advertised_efforts(self) -> None:
        # Spec #160: conversation create admits 'default' on a route whose
        # supported_efforts list is empty, and persists the controlled
        # binding with requested=effective='default' and no effort digest.
        with self.connect() as con:
            status = self.runtime_status("codex")
            now = datetime.now(timezone.utc).isoformat()
            con.execute(
                "INSERT INTO model_routes ("
                "harness,selector,provider_model,source,availability,"
                "headless_supported,high_effort_supported,supported_efforts,"
                "default_effort,cli_version,last_seen_at,stale,generation_id,"
                "evidence_kind,evidence_digest,source_fingerprint,"
                "harness_version,harness_compatibility,selector_binding,"
                "effort_metadata,adapter_metadata) VALUES ("
                "'codex','gpt-plain','gpt-plain','codex-cache','available',"
                "1,0,'[]',NULL,?,?,0,?,"
                "'codex-model-cache',?,?,?,'verified',?,?,?)",
                (
                    f"codex {status['version']}", now, "a" * 32,
                    "e" * 64, "f" * 64, status["version"],
                    json.dumps({"kind": "exact-model", "selector": "gpt-plain"}),
                    json.dumps({
                        "supported": [], "default": None,
                        "digests": {}, "native_variant_ids": {},
                    }),
                    "{}",
                ),
            )
        status, _, created = self.request(
            "POST", "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "model": "gpt-plain",
                  "effort": " DEFAULT "},
            key="model-default",
        )
        self.assertEqual(status, 201, created)
        self.assertEqual(created["route"]["effort"], "default")
        self.assertEqual(created["route"]["control_state"], "controlled")
        with self.connect() as con:
            row = con.execute(
                "SELECT route_binding FROM conversations "
                "WHERE creation_idempotency_key='model-default'"
            ).fetchone()
        binding = json.loads(row["route_binding"])
        conversation_routes.route_bindings.validate_v2_binding(binding)
        self.assertEqual(binding["requested_effort"], "default")
        self.assertEqual(binding["effective_effort"], "default")
        self.assertIsNone(binding["evidence_digest"])
        self.assertEqual(
            conversation_routes.route_bindings.digest_json(binding),
            created["route"]["binding_digest"],
        )

        status, _, error = self.request(
            "POST", "/api/conversations",
            body={"shell_id": 1, "harness": "codex", "model": "gpt-plain",
                  "effort": "high"},
            key="model-default-named",
        )
        self.assertEqual(status, 422, error)
        self.assertEqual(
            error["error"]["code"], "unsupported_thinking_level")
        self.assertEqual(
            error["error"]["details"]["default_effort"], "default")

    def test_legacy_creation_key_replays_without_v2_resolution(self) -> None:
        with self.connect() as con:
            con.execute(
                "INSERT INTO conversations "
                "(conversation_id,shell_id,owner_user_id,harness,model,effort,"
                "worktree,title,creation_idempotency_key,creation_request_hash) "
                "VALUES ('cv_11111111111111111111111111111111',1,1,'codex',"
                "'historical-model','MiXeD',?,'Legacy','legacy-key','old-hash')",
                (str(self.root / ".sc-worktrees" / "dev"),),
            )
        with mock.patch.object(
            conversation_routes.model_catalog,
            "harness_runtime_status",
            side_effect=AssertionError("legacy replay must not resolve v2"),
        ) as runtime_probe:
            status, _, replay = self.request(
                "POST", "/api/conversations",
                body={"shell_id": 1, "harness": "codex", "title": "Legacy"},
                key="legacy-key",
            )
        self.assertEqual(status, 201, replay)
        self.assertTrue(replay["route"]["legacy"])
        self.assertEqual(replay["route"]["effort"], "MiXeD")
        self.assertIsNone(replay["route"]["binding_digest"])
        runtime_probe.assert_not_called()

    def test_fnb_close_closes_sprint_chat_and_enables_coordinate_mode(
        self,
    ) -> None:
        conversation_id = self.seed_sprint_conversation()
        con = self.connect()
        try:
            before = tuple(
                con.execute(
                    "SELECT state,last_activity_at,version FROM conversations "
                    "WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()
            )
            wake_count = con.execute(
                "SELECT COUNT(*) FROM sprint_wake_outbox"
            ).fetchone()[0]
            generic_outbox_count = con.execute(
                "SELECT COUNT(*) FROM conversation_outbox"
            ).fetchone()[0]
        finally:
            con.close()

        status, _, viewed = self.request(
            "GET", f"/api/conversations/{conversation_id}"
        )

        self.assertEqual(status, 200, viewed)
        self.assertEqual(viewed["scope"], "sprint")
        con = self.connect()
        try:
            self.assertEqual(
                before,
                tuple(
                    con.execute(
                        "SELECT state,last_activity_at,version FROM conversations "
                        "WHERE conversation_id=?",
                        (conversation_id,),
                    ).fetchone()
                ),
            )
            self.assertEqual(
                wake_count,
                con.execute(
                    "SELECT COUNT(*) FROM sprint_wake_outbox"
                ).fetchone()[0],
            )
            self.assertEqual(
                generic_outbox_count,
                con.execute(
                    "SELECT COUNT(*) FROM conversation_outbox"
                ).fetchone()[0],
            )
        finally:
            con.close()

        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": viewed["version"], "state": "closed"},
        )
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"], "closed")
        con = self.connect()
        try:
            self.assertEqual(
                ("closed", 0, 1),
                tuple(
                    con.execute(
                        "SELECT c.state,"
                        "(SELECT COUNT(*) FROM active_shell_chats a "
                        " WHERE a.chat_id=c.conversation_id),s.coordinate_mode "
                        "FROM conversations c JOIN sprints s ON s.sprint_id=7 "
                        "WHERE c.conversation_id=?",
                        (conversation_id,),
                    ).fetchone()
                ),
            )
            event = con.execute(
                "SELECT actor_kind,payload FROM sprint_events "
                "WHERE sprint_id=7 AND event_type='coordinate_mode.enabled'"
            ).fetchone()
            self.assertEqual(event["actor_kind"], "fnb")
            self.assertEqual(
                json.loads(event["payload"])["conversation_id"],
                conversation_id,
            )
        finally:
            con.close()

    def test_sprint_managed_tracks_lifecycle_and_frees_close_after_terminal(
        self,
    ) -> None:
        conversation_id = self.seed_sprint_conversation()

        status, _, armed = self.request(
            "GET", f"/api/conversations/{conversation_id}"
        )
        self.assertEqual(status, 200, armed)
        self.assertTrue(armed["sprint_managed"])

        with self.connect() as con:
            con.execute(
                "UPDATE sprints SET lifecycle='paused',"
                "paused_at=datetime('now') WHERE sprint_id=7"
            )
        status, _, paused = self.request(
            "GET", f"/api/conversations/{conversation_id}"
        )
        self.assertEqual(status, 200, paused)
        self.assertTrue(paused["sprint_managed"])

        with self.connect() as con:
            con.execute(
                "UPDATE sprints SET lifecycle='armed' WHERE sprint_id=7"
            )
            con.execute(
                "UPDATE sprints SET lifecycle='completed',"
                "terminal_outcome='success',completed_at=datetime('now') "
                "WHERE sprint_id=7"
            )
        status, _, done = self.request(
            "GET", f"/api/conversations/{conversation_id}"
        )
        self.assertEqual(status, 200, done)
        self.assertFalse(done["sprint_managed"])

        status, _, listed = self.request(
            "GET", "/api/conversations?shell_id=1&open=true"
        )
        self.assertEqual(status, 200, listed)
        listed_item = next(
            item
            for item in listed["items"]
            if item["conversation_id"] == conversation_id
        )
        self.assertFalse(listed_item["sprint_managed"])

        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": done["version"], "state": "closed"},
        )
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"], "closed")
        self.assertFalse(closed["sprint_managed"])

    def test_normal_conversation_is_never_sprint_managed(self) -> None:
        created = self.create()
        self.assertFalse(created["sprint_managed"])

    def test_operator_boundary_rejects_tokens_and_cross_site_mutations(self) -> None:
        status, _, obj = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "codex"},
        )
        self.assertEqual(status, 422)
        self.assertEqual(obj["error"]["code"], "IDEMPOTENCY_KEY_REQUIRED")

        status, _, obj = self.request(
            "GET",
            "/api/conversations",
            extra_headers={"Authorization": "Bearer shell-token"},
        )
        self.assertEqual(status, 403)
        self.assertEqual(obj["error"]["code"], "OPERATOR_REQUIRED")
        # Feature #91 E6: the confusion first, then the ownership fact.
        self.assertEqual(
            obj["error"]["message"],
            "the browser profile and its chats belong to the operator; a shell "
            "drives, it does not own: conversations are owned by the browser operator",
        )

        status, _, obj = self.request(
            "GET",
            "/api/conversations",
            extra_headers={"Authorization": "Bearer stale"},
        )
        self.assertEqual(status, 401)
        self.assertEqual(obj["error"]["code"], "UNAUTHORIZED")

        status, _, obj = self.request(
            "POST",
            "/api/conversations",
            body={"shell_id": 1, "harness": "codex"},
            key="cross-site",
            extra_headers={
                "Origin": "https://hostile.example",
                "Sec-Fetch-Site": "cross-site",
            },
        )
        self.assertEqual(status, 403)
        self.assertEqual(obj["error"]["code"], "NOT_SAME_ORIGIN")

    def test_expired_prompt_api_replay_returns_original_cancelled_identity(self) -> None:
        chat = self.create(key="retention-chat", title="old title")["conversation_id"]
        path = f"/api/conversations/{chat}/messages"
        status, _, first = self.request(
            "POST", path, key="retention-prompt", body={"text": "old prompt"},
        )
        self.assertEqual(status, 202)
        message_id = first["message"]["message_id"]
        now = datetime.now(UTC) + timedelta(days=30, seconds=1)
        with closing(self.connect()) as con:
            self.assertEqual(conversation_retention.run_batch(con, now=now)["messages"], 1)
        status, _, replay = self.request(
            "POST", path, key="retention-prompt", body={"text": "old prompt"},
        )
        self.assertEqual(status, 202)
        self.assertEqual(
            (replay["message"]["message_id"], replay["message"]["state"],
             replay["message"]["body"], replay["message"]["content_expired_at"]),
            (message_id, "cancelled", "[Expired conversation content]", now.isoformat()),
        )
        status, _, page = self.request("GET", path)
        self.assertEqual(status, 200)
        self.assertEqual(page["items"], [replay["message"]])
        status, _, chat_row = self.request("GET", f"/api/conversations/{chat}")
        self.assertEqual(status, 200)
        self.assertEqual((chat_row["title"], chat_row["state"]), (None, "idle"))

    def test_message_outbox_event_commit_atomically_before_broker_wake(self) -> None:
        conversation = self.create()
        conversation_id = conversation["conversation_id"]
        observed = []

        def notified():
            con = self.connect()
            observed.append(
                (
                    con.execute(
                        "SELECT COUNT(*) FROM conversation_messages"
                    ).fetchone()[0],
                    con.execute("SELECT COUNT(*) FROM conversation_outbox").fetchone()[
                        0
                    ],
                    con.execute(
                        "SELECT COUNT(*) FROM conversation_events "
                        "WHERE event_type='message.accepted'"
                    ).fetchone()[0],
                )
            )
            con.close()
            return True

        with mock.patch.object(
            conversation_routes.conversation_broker,
            "notify_commit",
            side_effect=notified,
        ):
            status, _, accepted = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/messages",
                body={"text": "hello"},
                key="message-1",
            )
        self.assertEqual(status, 202, accepted)
        self.assertEqual(observed, [(1, 1, 1)])
        self.assertEqual(accepted["queue_position"], 1)
        self.assertEqual(accepted["message"]["state"], "queued")

        replay_status, _, replay = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "hello"},
            key="message-1",
        )
        self.assertEqual(replay_status, 202)
        self.assertEqual(
            replay["message"]["message_id"],
            accepted["message"]["message_id"],
        )
        con = self.connect()
        self.assertEqual(
            con.execute("SELECT COUNT(*) FROM conversation_messages").fetchone()[0],
            1,
        )
        con.close()

        status, _, conflict = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "not hello"},
            key="message-1",
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "MESSAGE_IDEMPOTENCY_CONFLICT")

    def test_message_stacked_during_run_queues_without_interrupting(self) -> None:
        conversation_id = self.create()["conversation_id"]
        status, _, first = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "keep working"},
            key="message-active",
        )
        self.assertEqual(status, 202, first)
        run = conversation_broker.BrokerStore(self.db_path).claim_next("test")
        self.assertIsNotNone(run)

        status, _, stacked = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "do this next"},
            key="message-stacked",
        )
        self.assertEqual(status, 202, stacked)
        self.assertEqual(stacked["queue_position"], 1)
        self.assertEqual(stacked["message"]["state"], "queued")

        con = self.connect()
        conversation_state = con.execute(
            "SELECT state FROM conversations WHERE conversation_id=?",
            (conversation_id,),
        ).fetchone()[0]
        interrupt_events = con.execute(
            "SELECT COUNT(*) FROM conversation_events "
            "WHERE conversation_id=? AND event_type='run.interrupt.requested'",
            (conversation_id,),
        ).fetchone()[0]
        control_messages = con.execute(
            "SELECT COUNT(*) FROM conversation_messages "
            "WHERE conversation_id=? AND message_kind='control'",
            (conversation_id,),
        ).fetchone()[0]
        con.close()
        self.assertEqual(conversation_state, "running")
        self.assertEqual(interrupt_events, 0)
        self.assertEqual(control_messages, 0)

    def test_cursor_pages_have_no_duplicates_and_patch_uses_version(self) -> None:
        created = [
            self.create(key=f"create-{number}")
            for number in range(3)
        ]
        identifiers = {item["conversation_id"] for item in created}
        seen = []
        cursor = None
        while True:
            path = "/api/conversations?limit=1"
            if cursor:
                path += f"&cursor={cursor}"
            status, _, page = self.request("GET", path)
            self.assertEqual(status, 200, page)
            seen.extend(item["conversation_id"] for item in page["items"])
            cursor = page["next_cursor"]
            if cursor is None:
                break
        self.assertEqual(set(seen), identifiers)
        self.assertEqual(len(seen), 3)

        conversation_id = created[-1]["conversation_id"]
        status, _, current = self.request(
            "GET",
            f"/api/conversations/{conversation_id}",
        )
        self.assertEqual(status, 200, current)
        version = current["version"]
        status, _, updated = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": version, "title": "Renamed"},
        )
        self.assertEqual(status, 200, updated)
        self.assertEqual(updated["title"], "Renamed")
        self.assertEqual(updated["version"], version + 1)
        status, _, conflict = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": version, "title": "Stale"},
        )
        self.assertEqual(status, 409)
        self.assertEqual(conflict["error"]["code"], "CONVERSATION_VERSION_CONFLICT")

    def test_star_round_trip_is_durable_versioned_and_preserves_activity(self) -> None:
        created = self.create(title="Keep my place")
        self.assertFalse(created["starred"])
        conversation_id = created["conversation_id"]
        original_version = created["version"]
        original_activity = created["last_activity_at"]

        status, _, starred = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": original_version, "starred": True},
        )

        self.assertEqual(status, 200, starred)
        self.assertTrue(starred["starred"])
        self.assertEqual(starred["version"], original_version + 1)
        self.assertEqual(starred["title"], "Keep my place")
        self.assertEqual(starred["state"], "idle")
        self.assertEqual(starred["last_activity_at"], original_activity)
        with closing(self.connect()) as con:
            row = con.execute(
                "SELECT starred,title,state,last_activity_at,version "
                "FROM conversations WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            self.assertEqual(
                tuple(row),
                (1, "Keep my place", "idle", original_activity, original_version + 1),
            )

        conflict_status, _, conflict = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": original_version, "starred": False},
        )
        self.assertEqual(conflict_status, 409, conflict)
        self.assertEqual(
            conflict["error"]["code"],
            "CONVERSATION_VERSION_CONFLICT",
        )
        with closing(self.connect()) as con:
            self.assertEqual(
                con.execute(
                    "SELECT starred FROM conversations WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()[0],
                1,
            )

    def test_star_requires_boolean_and_closed_history_remains_starrable(self) -> None:
        created = self.create()
        conversation_id = created["conversation_id"]

        status, _, invalid = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": created["version"], "starred": 1},
        )
        self.assertEqual(status, 422, invalid)
        self.assertEqual(invalid["error"]["code"], "VALIDATION_ERROR")
        with closing(self.connect()) as con:
            self.assertEqual(
                tuple(con.execute(
                    "SELECT starred,version FROM conversations "
                    "WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()),
                (0, created["version"]),
            )

        close_status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": created["version"], "state": "closed"},
        )
        self.assertEqual(close_status, 200, closed)
        star_status, _, starred = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": closed["version"], "starred": True},
        )
        self.assertEqual(star_status, 200, starred)
        self.assertEqual(starred["state"], "closed")
        self.assertTrue(starred["starred"])
        self.assertEqual(starred["version"], closed["version"] + 1)

    def test_sending_to_a_closed_chat_reopens_and_queues(self) -> None:
        conversation = self.create(key="reopen-chat")
        conversation_id = conversation["conversation_id"]
        con = self.connect()
        try:
            con.execute(
                "UPDATE conversations SET harness_session_ref='native-123' "
                "WHERE conversation_id=?",
                (conversation_id,),
            )
            con.commit()
        finally:
            con.close()
        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": conversation["version"], "state": "closed"},
        )
        self.assertEqual(status, 200, closed)

        status, _, accepted = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "picking this back up"},
            key="reopen-send",
        )
        self.assertEqual(status, 202, accepted)
        self.assertEqual(accepted["message"]["state"], "queued")

        con = self.connect()
        try:
            row = con.execute(
                "SELECT state,closed_at,harness_session_ref "
                "FROM conversations WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()
            events = [
                item[0]
                for item in con.execute(
                    "SELECT event_type FROM conversation_events "
                    "WHERE conversation_id=? ORDER BY sequence",
                    (conversation_id,),
                )
            ]
        finally:
            con.close()
        self.assertEqual(row["state"], "queued")
        self.assertIsNone(row["closed_at"])
        self.assertEqual(row["harness_session_ref"], "native-123")
        self.assertIn("conversation.reopened", events)
        self.assertLess(
            events.index("conversation.closed"),
            events.index("conversation.reopened"),
        )
        status, _, projection = self.request(
            "GET",
            f"/api/conversations/{conversation_id}",
        )
        self.assertEqual(status, 200, projection)
        self.assertEqual(projection["state"], "queued")
        self.assertIsNone(projection["closed_at"])
        self.assertIsNone(projection["close_requested_at"])

    def test_reopening_a_chat_closes_the_open_idle_chat(self) -> None:
        first = self.create(key="reopen-first", title="First")
        second = self.create(key="reopen-second", title="Second")

        status, _, accepted = self.request(
            "POST",
            f"/api/conversations/{first['conversation_id']}/messages",
            body={"text": "back to the first thread"},
            key="reopen-first-send",
        )
        self.assertEqual(status, 202, accepted)

        con = self.connect()
        try:
            rows = con.execute(
                "SELECT conversation_id,state,closed_at FROM conversations"
            ).fetchall()
            reason = con.execute(
                "SELECT payload FROM conversation_events "
                "WHERE conversation_id=? "
                "AND event_type='conversation.closed' "
                "ORDER BY sequence DESC LIMIT 1",
                (second["conversation_id"],),
            ).fetchone()[0]
        finally:
            con.close()
        by_id = {row["conversation_id"]: row for row in rows}
        self.assertEqual(by_id[first["conversation_id"]]["state"], "queued")
        self.assertIsNone(by_id[first["conversation_id"]]["closed_at"])
        self.assertEqual(by_id[second["conversation_id"]]["state"], "closed")
        self.assertIsNotNone(by_id[second["conversation_id"]]["closed_at"])
        self.assertEqual(
            json.loads(reason)["reason"],
            "another browser chat reopened",
        )

    def test_reopen_refuses_while_the_open_chat_turn_is_running(self) -> None:
        first = self.create(key="busy-reopen-first")
        second = self.create(key="busy-reopen-second")
        con = self.connect()
        try:
            con.execute(
                "UPDATE conversations SET state='queued' "
                "WHERE conversation_id=?",
                (second["conversation_id"],),
            )
            con.commit()
        finally:
            con.close()

        status, _, error = self.request(
            "POST",
            f"/api/conversations/{first['conversation_id']}/messages",
            body={"text": "not yet"},
            key="busy-reopen-send",
        )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "BROWSER_CHAT_BUSY")
        con = self.connect()
        try:
            state = con.execute(
                "SELECT state FROM conversations WHERE conversation_id=?",
                (first["conversation_id"],),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(state, "closed")

    def test_reopen_refuses_a_live_cli_owner(self) -> None:
        conversation = self.create(key="cli-reopen")
        conversation_id = conversation["conversation_id"]
        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": conversation["version"], "state": "closed"},
        )
        self.assertEqual(status, 200, closed)

        with mock.patch.object(
            conversation_routes,
            "_live_shell_session",
            return_value="busy",
        ):
            status, _, error = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/messages",
                body={"text": "shell is occupied"},
                key="cli-reopen-send",
            )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "SHELL_BUSY")
        con = self.connect()
        try:
            state = con.execute(
                "SELECT state FROM conversations WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
        finally:
            con.close()
        self.assertEqual(state, "closed")

    def seed_lingering_process(
        self,
        conversation_id: str,
        *,
        pid: int = 4242,
        start_ticks: int = 990,
        process_group_id: int = 4200,
    ) -> int:
        """A finished run whose recorded process the registry still links."""
        con = self.connect()
        try:
            con.execute(
                "UPDATE active_shell_chats SET process_pid=?,"
                "process_start_ticks=?,updated_at='2026-09-04 10:00:00' "
                "WHERE chat_id=?",
                (pid, start_ticks, conversation_id),
            )
            message_id = int(
                con.execute(
                    "INSERT INTO conversation_messages "
                    "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                    "idempotency_key,request_hash,state,completed_at) "
                    "VALUES (?,'user','1','prompt','done','linger','h',"
                    "'completed',datetime('now'))",
                    (conversation_id,),
                ).lastrowid
            )
            run_id = int(
                con.execute(
                    "INSERT INTO conversation_runs "
                    "(conversation_id,shell_id,trigger_message_id,lease_owner,"
                    "lease_expires_at,state,started_at,ended_at,process_pid,"
                    "process_start_ticks,process_group_id) "
                    "VALUES (?,1,?,'fixture','2026-09-04 11:00:00','succeeded',"
                    "'2026-09-04 10:00:00','2026-09-04 10:01:00',?,?,?)",
                    (
                        conversation_id,
                        message_id,
                        pid,
                        start_ticks,
                        process_group_id,
                    ),
                ).lastrowid
            )
            con.commit()
        finally:
            con.close()
        return run_id

    def test_projection_names_a_lingering_process_from_the_registry(self) -> None:
        conversation_id = self.create(key="linger-projection")["conversation_id"]
        self.seed_lingering_process(conversation_id)
        with mock.patch.object(
            conversation_routes.active_chat_registry,
            "process_details",
            return_value=conversation_routes.active_chat_registry.ProcessIdentity(
                4242, 990, 4200
            ),
        ):
            status, _, projection = self.request(
                "GET", f"/api/conversations/{conversation_id}"
            )
        self.assertEqual(status, 200, projection)
        self.assertEqual(
            projection["process"],
            {
                "pid": 4242,
                "start_ticks": 990,
                "alive": True,
                "lingering": True,
                "since": "2026-09-04 10:00:00",
            },
        )

    def test_projection_process_is_null_without_a_registry_row(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(con, number=61)
            con.commit()
        status, _, projection = self.request(
            "GET", f"/api/conversations/{conversation_id}"
        )
        self.assertEqual(status, 200, projection)
        self.assertEqual(
            projection["process"],
            {
                "pid": None,
                "start_ticks": None,
                "alive": False,
                "lingering": False,
                "since": None,
            },
        )

    def test_interrupting_a_lingering_turn_signals_its_process_group(self) -> None:
        conversation_id = self.create(key="linger-stop")["conversation_id"]
        run_id = self.seed_lingering_process(conversation_id)
        with (
            mock.patch.object(
                conversation_routes.active_chat_registry,
                "has_live_process",
                return_value=True,
            ),
            mock.patch.object(
                conversation_routes, "_SIGNAL_GROUP"
            ) as signal_group,
        ):
            status, _, receipt = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/interruptions",
                body={},
                key="linger-interrupt",
            )
        self.assertEqual(status, 202, receipt)
        self.assertEqual(receipt["run_id"], run_id)
        signal_group.assert_called_once_with(4200, conversation_routes.signal.SIGINT)
        with closing(self.connect()) as con:
            events = con.execute(
                "SELECT payload FROM conversation_events "
                "WHERE run_id=? AND event_type='run.interrupt.requested'",
                (run_id,),
            ).fetchall()
        self.assertEqual(len(events), 1)
        self.assertEqual(
            json.loads(events[0]["payload"]), {"lingering": True, "pid": 4242}
        )

    def test_stop_reaches_the_lingering_process_past_a_deferred_run(self) -> None:
        # halo DEV2: a wake queued run 3770, deferred SHELL_LINGERING behind
        # pid 43329. Stop found that leased run first — no process of its own —
        # and interrupted it, so the process holding the chat never heard Stop.
        conversation_id = self.create(key="linger-deferred")["conversation_id"]
        lingering_run = self.seed_lingering_process(conversation_id)
        with closing(self.connect()) as con:
            message_id = int(con.execute(
                "INSERT INTO conversation_messages "
                "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                "idempotency_key,request_hash,state) "
                "VALUES (?,'engine','wake','prompt','wake','deferred','h2','running')",
                (conversation_id,),
            ).lastrowid)
            deferred_run = int(con.execute(
                "INSERT INTO conversation_runs "
                "(conversation_id,shell_id,trigger_message_id,lease_owner,"
                "lease_expires_at,state) "
                "VALUES (?,1,?,'fixture','2026-09-04 11:00:00','leased')",
                (conversation_id, message_id),
            ).lastrowid)
            con.commit()
        with (
            mock.patch.object(
                conversation_routes.active_chat_registry,
                "has_live_process",
                return_value=True,
            ),
            mock.patch.object(conversation_routes, "_SIGNAL_GROUP") as signal_group,
            mock.patch.object(conversation_routes, "_request_interrupt") as broker,
        ):
            status, _, receipt = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/interruptions",
                body={},
                key="linger-deferred-stop",
            )
        self.assertEqual(status, 202, receipt)
        self.assertNotEqual(receipt["run_id"], deferred_run)
        self.assertEqual(receipt["run_id"], lingering_run)
        signal_group.assert_called_once_with(4200, conversation_routes.signal.SIGINT)
        broker.assert_not_called()

    def close(self, conversation_id: str):
        _, _, latest = self.request("GET", f"/api/conversations/{conversation_id}")
        return self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": latest["version"], "state": "closed"},
        )

    def test_close_kills_the_lingering_process_it_unlinks(self) -> None:
        conversation_id = self.create(key="linger-close")["conversation_id"]
        self.seed_lingering_process(conversation_id)
        liveness = conversation_routes.run_mod.shell_liveness
        with mock.patch.object(liveness, "terminate", return_value=[]) as kill:
            status, _, closed = self.close(conversation_id)
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"], "closed")
        kill.assert_called_once_with([(4242, 990)])

    def test_close_without_a_process_kills_nothing(self) -> None:
        conversation_id = self.create(key="plain-close")["conversation_id"]
        liveness = conversation_routes.run_mod.shell_liveness
        with mock.patch.object(liveness, "terminate") as kill:
            status, _, closed = self.close(conversation_id)
        self.assertEqual(status, 200, closed)
        kill.assert_not_called()

    def test_close_still_closes_when_the_kill_cannot_signal(self) -> None:
        conversation_id = self.create(key="linger-close-eperm")["conversation_id"]
        self.seed_lingering_process(conversation_id)
        liveness = conversation_routes.run_mod.shell_liveness
        with mock.patch.object(
            liveness, "terminate", side_effect=PermissionError(1, "Operation not permitted")
        ), redirect_stdout(io.StringIO()) as out:
            status, _, closed = self.close(conversation_id)
        self.assertEqual(status, 200, closed)
        self.assertEqual(closed["state"], "closed")
        self.assertIn("left to the reaper", out.getvalue())

    def test_interrupting_an_idle_chat_without_a_process_stays_terminal(self) -> None:
        conversation_id = self.create(key="linger-dead")["conversation_id"]
        self.seed_lingering_process(conversation_id)
        with mock.patch.object(
            conversation_routes.active_chat_registry,
            "has_live_process",
            return_value=False,
        ):
            status, _, error = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/interruptions",
                body={},
                key="linger-dead-interrupt",
            )
        self.assertEqual(status, 409, error)
        self.assertEqual(error["error"]["code"], "RUN_ALREADY_TERMINAL")

    def test_creating_a_chat_names_the_browser_session_holding_the_shell(self) -> None:
        holder = "cv_" + "b" * 32
        with (
            mock.patch.object(
                conversation_routes, "_wait_for_cli_release", return_value="browser"
            ),
            mock.patch.object(
                conversation_routes,
                "_browser_sessions",
                return_value=[
                    {"pid": 4242, "conversation_id": holder, "lingering": True}
                ],
            ),
        ):
            status, _, error = self.request(
                "POST",
                "/api/conversations",
                body={"shell_id": 1, "harness": "codex"},
                key="browser-owned-shell",
            )
        self.assertEqual(status, 409, error)
        self.assertEqual(error["error"]["code"], "SHELL_BUSY")
        self.assertEqual(error["error"]["details"]["conversation_id"], holder)
        self.assertEqual(error["error"]["details"]["pid"], 4242)
        self.assertIn(holder, error["error"]["message"])

    def test_closed_sprint_conversation_never_reopens(self) -> None:
        conversation_id = self.seed_sprint_conversation()
        con = self.connect()
        try:
            con.execute(
                "UPDATE conversations SET state='closed',"
                "closed_at=datetime('now') WHERE conversation_id=?",
                (conversation_id,),
            )
            con.commit()
        finally:
            con.close()

        status, _, error = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "sprint chats stay managed"},
            key="sprint-reopen-send",
        )
        self.assertEqual(status, 409)
        self.assertEqual(error["error"]["code"], "SPRINT_CONVERSATION_MANAGED")

    def test_reopen_outscopes_a_stale_close_request(self) -> None:
        conversation = self.create(key="stale-close-request")
        conversation_id = conversation["conversation_id"]
        con = self.connect()
        try:
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload) VALUES (?,"
                "(SELECT COALESCE(MAX(sequence),0)+1 FROM conversation_events"
                " WHERE conversation_id=?),"
                "'conversation.close.requested','{}')",
                (conversation_id, conversation_id),
            )
            con.commit()
        finally:
            con.close()
        status, _, closed = self.request(
            "PATCH",
            f"/api/conversations/{conversation_id}",
            body={"version": conversation["version"], "state": "closed"},
        )
        self.assertEqual(status, 200, closed)

        status, _, accepted = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "the old close request must not strand this"},
            key="stale-close-send",
        )
        self.assertEqual(status, 202, accepted)
        status, _, projection = self.request(
            "GET",
            f"/api/conversations/{conversation_id}",
        )
        self.assertEqual(status, 200, projection)
        self.assertEqual(projection["state"], "queued")
        self.assertIsNone(projection["close_requested_at"])

    def test_message_cursor_and_auditable_idempotent_interruption(self) -> None:
        conversation_id = self.create()["conversation_id"]
        message_ids = []
        for number in range(3):
            status, _, accepted = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/messages",
                body={"text": f"message {number}"},
                key=f"message-{number}",
            )
            self.assertEqual(status, 202, accepted)
            message_ids.append(accepted["message"]["message_id"])

        status, _, first = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/messages?limit=2",
        )
        self.assertEqual(status, 200, first)
        self.assertEqual(
            [item["message_id"] for item in first["items"]],
            message_ids[:2],
        )
        status, _, second = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/messages"
            f"?limit=2&cursor={first['next_cursor']}",
        )
        self.assertEqual(status, 200, second)
        self.assertEqual(
            [item["message_id"] for item in second["items"]],
            message_ids[2:],
        )

        run = conversation_broker.BrokerStore(self.db_path).claim_next("test")
        self.assertIsNotNone(run)
        with mock.patch.object(
            conversation_routes.conversation_broker,
            "interrupt_run",
            return_value=True,
        ) as interrupt:
            status, _, receipt = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/interruptions",
                body={"run_id": run.run_id},
                key="interrupt-1",
            )
            self.assertEqual(status, 202, receipt)
            replay_status, _, replay = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/interruptions",
                body={"run_id": run.run_id},
                key="interrupt-1",
            )
        self.assertEqual(replay_status, 202)
        self.assertEqual(
            replay["interruption"]["message_id"],
            receipt["interruption"]["message_id"],
        )
        self.assertEqual(interrupt.call_count, 2)
        self.assertEqual(receipt["interruption"]["message_kind"], "control")
        self.assertEqual(receipt["interruption"]["state"], "completed")

        con = self.connect()
        controls = con.execute(
            "SELECT COUNT(*) FROM conversation_messages WHERE message_kind='control'"
        ).fetchone()[0]
        con.close()
        self.assertEqual(controls, 1)

    def test_interruption_intent_survives_a_temporarily_absent_broker(self) -> None:
        conversation_id = self.create()["conversation_id"]
        status, _, _ = self.request(
            "POST",
            f"/api/conversations/{conversation_id}/messages",
            body={"text": "long turn"},
            key="message-long",
        )
        self.assertEqual(status, 202)
        run = conversation_broker.BrokerStore(self.db_path).claim_next("test")
        self.assertIsNotNone(run)
        unavailable = conversation_broker.BrokerError(
            "CONVERSATION_BROKER_UNAVAILABLE",
            "test broker is restarting",
        )
        with mock.patch.object(
            conversation_routes.conversation_broker,
            "interrupt_run",
            side_effect=unavailable,
        ):
            status, _, receipt = self.request(
                "POST",
                f"/api/conversations/{conversation_id}/interruptions",
                body={"run_id": run.run_id},
                key="interrupt-durable",
            )
        self.assertEqual(status, 202, receipt)
        con = self.connect()
        event = con.execute(
            "SELECT event_type FROM conversation_events "
            "WHERE run_id=? ORDER BY sequence DESC LIMIT 1",
            (run.run_id,),
        ).fetchone()
        con.close()
        self.assertEqual(event["event_type"], "run.interrupt.requested")


class ShellChatTitleTest(ConversationApiCase):
    """`sc mem title`: a shell names its own untitled active chat."""

    def title(self, shell_id: int, value) -> dict:
        con = conversation_routes._db()
        try:
            return conversation_routes.title_active_chat(con, shell_id, value)
        finally:
            con.close()

    def test_untitled_active_chat_takes_the_name_once(self) -> None:
        created = self.create()
        conversation_id = created["conversation_id"]
        receipt = self.title(1, "  Auto chat titles  ")
        self.assertEqual(receipt, {
            "applied": True, "conversation_id": conversation_id,
            "title": "Auto chat titles",
        })
        status, _, current = self.request(
            "GET", f"/api/conversations/{conversation_id}")
        self.assertEqual(status, 200, current)
        self.assertEqual(current["title"], "Auto chat titles")
        self.assertEqual(current["version"], created["version"] + 1)
        with closing(self.connect()) as con:
            event = con.execute(
                "SELECT event_type,payload FROM conversation_events "
                "WHERE conversation_id=? ORDER BY sequence DESC LIMIT 1",
                (conversation_id,),
            ).fetchone()
        self.assertEqual(event["event_type"], "conversation.renamed")
        self.assertEqual(json.loads(event["payload"]), {"title": "Auto chat titles"})

        again = self.title(1, "Something else")
        self.assertFalse(again["applied"])
        self.assertEqual(again["reason"], "already titled")
        self.assertEqual(again["title"], "Auto chat titles")

    def test_operator_title_stands(self) -> None:
        self.create(title="FnB named this")
        receipt = self.title(1, "Shell guess")
        self.assertFalse(receipt["applied"])
        self.assertEqual(receipt["title"], "FnB named this")

    def test_no_active_chat_is_a_reported_no_op(self) -> None:
        self.create()
        self.assertEqual(self.title(2, "Review chat"),
                         {"applied": False, "reason": "no active chat"})

    def test_title_is_nonblank_and_capped(self) -> None:
        self.create()
        for bad in ("", "   ", None, "x" * 36):
            with self.assertRaises(conversation_routes.ApiError):
                self.title(1, bad)
        self.assertTrue(self.title(1, "x" * 35)["applied"])


class ConversationMessageOrderTest(ConversationApiCase):
    def seed_messages(self, count: int = 105) -> tuple[str, list[int]]:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(con, number=880)
            message_ids = []
            for number in range(count):
                cursor = con.execute(
                    "INSERT INTO conversation_messages "
                    "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                    "idempotency_key,request_hash,state,completed_at) "
                    "VALUES (?,'user','operator','prompt',?,?,?,'completed',"
                    "'2026-09-30 12:00:00')",
                    (conversation_id, f"message {number}", f"key-{number}", f"hash-{number}"),
                )
                message_ids.append(int(cursor.lastrowid))
            con.commit()
        return conversation_id, message_ids

    def test_message_order_defaults_ascending_and_descending_pages_read_newest_states(self) -> None:
        conversation_id, message_ids = self.seed_messages()
        path = f"/api/conversations/{conversation_id}/messages"
        for query in ("?limit=100", "?order=asc&limit=100"):
            with self.subTest(query=query):
                status, _, page = self.request("GET", path + query)
                self.assertEqual(status, 200, page)
                self.assertEqual([item["message_id"] for item in page["items"]], message_ids[:100])

        status, _, first = self.request("GET", path + "?order=desc&limit=100")
        self.assertEqual(status, 200, first)
        self.assertEqual(
            [item["message_id"] for item in first["items"]], list(reversed(message_ids[5:])),
        )
        self.assertEqual(first["items"][0]["body"], "message 104")
        self.assertEqual(first["items"][0]["state"], "completed")
        self.assertEqual(
            conversation_routes._cursor_decode(first["next_cursor"], "message")["order"],
            "desc",
        )
        status, _, second = self.request(
            "GET", path + f"?order=desc&limit=100&cursor={first['next_cursor']}",
        )
        self.assertEqual(status, 200, second)
        self.assertEqual(
            [item["message_id"] for item in second["items"]], list(reversed(message_ids[:5])),
        )
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(
            len({item["message_id"] for item in first["items"] + second["items"]}),
            105,
        )

        empty_id = self.create()["conversation_id"]
        status, _, empty = self.request(
            "GET", f"/api/conversations/{empty_id}/messages?order=desc",
        )
        self.assertEqual(status, 200, empty)
        self.assertEqual(empty, {"items": [], "next_cursor": None})

    def test_message_cursors_bind_order_and_preserve_legacy_ascending_cursors(self) -> None:
        conversation_id, message_ids = self.seed_messages(count=3)
        path = f"/api/conversations/{conversation_id}/messages"
        for order, other in (("asc", "desc"), ("desc", "asc")):
            status, _, first = self.request("GET", path + f"?order={order}&limit=2")
            self.assertEqual(status, 200, first)
            queries = [f"?order={other}"]
            if order == "desc":
                queries.append("")
            for query in queries:
                with self.subTest(order=order, query=query):
                    separator = "&" if query else "?"
                    status, _, error = self.request(
                        "GET", path + f"{query}{separator}cursor={first['next_cursor']}",
                    )
                    self.assertEqual(status, 422, error)
                    self.assertEqual(error["error"]["code"], "CURSOR_INVALID")

        legacy = conversation_routes._cursor_encode({"v": 1, "id": message_ids[1]})
        status, _, page = self.request("GET", path + f"?cursor={legacy}")
        self.assertEqual(status, 200, page)
        self.assertEqual([item["message_id"] for item in page["items"]], message_ids[2:])
        status, _, error = self.request("GET", path + f"?order=desc&cursor={legacy}")
        self.assertEqual(status, 422, error)
        self.assertEqual(error["error"]["code"], "CURSOR_INVALID")

    def test_message_order_rejects_malformed_repeated_values_and_keeps_owner_isolation(self) -> None:
        conversation_id, _ = self.seed_messages(count=1)
        path = f"/api/conversations/{conversation_id}/messages"
        for query in (
            "order=", "order", "order=DESC", "order=sideways", "order=%20desc",
            "order=asc&order=desc", "order=desc&order=desc", "order=&order=asc",
        ):
            with self.subTest(query=query):
                status, _, error = self.request("GET", path + "?" + query)
                self.assertEqual(status, 422, error)
                self.assertEqual(error["error"]["code"], "VALIDATION_ERROR")

        with closing(self.connect()) as con:
            foreign_id = self.seed_conversation(con, number=881, owner_user_id=2)
            con.commit()
        for query in ("order=asc", "order=desc", "order=invalid"):
            with self.subTest(foreign_query=query):
                status, _, error = self.request(
                    "GET", f"/api/conversations/{foreign_id}/messages?{query}",
                )
                self.assertEqual(status, 404, error)
                self.assertEqual(error["error"]["code"], "CONVERSATION_NOT_FOUND")


class ConversationPerformanceFixtureTest(ConversationApiCase):
    def seed_index_fixture(self, con):
        conversation_id = self.seed_conversation(con, number=720)
        message_ids, sequence = self.seed_transcript(
            con, conversation_id=conversation_id, turns=45, deltas_per_turn=10,
        )
        other = self.seed_conversation(con, number=721)
        self.seed_transcript(
            con, conversation_id=other, turns=5, deltas_per_turn=2000,
        )
        con.commit()
        return conversation_id, message_ids, sequence

    def assert_index_plan(self, con, statement, indexes):
        details = [row[3] for row in con.execute(
            "EXPLAIN QUERY PLAN " + statement,
        )]
        self.assertFalse(any("USE TEMP B-TREE" in detail for detail in details), details)
        for table, index in indexes.items():
            self.assertFalse(any(
                detail.split()[:2] == ["SCAN", table] for detail in details
            ), details)
            self.assertTrue(any(
                detail.startswith(f"SEARCH {table} USING ") and index in detail
                for detail in details
            ), details)
        return details

    def test_close_and_reopen_probes_seek_by_conversation_and_event_type(self) -> None:
        with closing(self.connect()) as con:
            conversation_id, _, sequence = self.seed_index_fixture(con)
            con.execute(
                "UPDATE conversations SET state='idle',closed_at=NULL "
                "WHERE conversation_id=?", (conversation_id,),
            )
            # Cover no request, a request outscoped by reopen, and a fresh request.
            for event_types, expected in (
                ((), None),
                (("conversation.close.requested", "conversation.reopened"), None),
                (("conversation.close.requested",), "2026-07-30 15:00:00"),
            ):
                with self.subTest(event_types=event_types):
                    for event_type in event_types:
                        sequence += 1
                        con.execute(
                            "INSERT INTO conversation_events "
                            "(conversation_id,sequence,event_type,payload,created_at) "
                            "VALUES (?,?,?,'{}','2026-07-30 15:00:00')",
                            (conversation_id, sequence, event_type),
                        )
                    con.commit()
                    statements = []
                    con.set_trace_callback(statements.append)
                    row = conversation_routes._conversation_row(con, conversation_id, 1)
                    _, _, page = decoded(conversation_routes._list_conversations(
                        con, {"user_id": 1}, {"shell_id": ["1"], "open": ["true"]},
                    ))
                    con.set_trace_callback(None)
                    self.assertEqual(row["close_requested_at"], expected)
                    self.assertEqual(page["items"][0]["close_requested_at"], expected)
                    self.assertEqual(len(statements), 2)
                    for statement in statements:
                        details = self.assert_index_plan(con, statement, {
                            alias: "idx_conversation_events_conversation_type_sequence"
                            for alias in ("requested", "reopened")
                        })
                        for alias in ("requested", "reopened"):
                            self.assertTrue(any(
                                detail.startswith(f"SEARCH {alias} ")
                                and "conversation_id=? AND event_type=?" in detail
                                for detail in details
                            ), details)

    def test_message_pages_seek_in_message_id_order(self) -> None:
        with closing(self.connect()) as con:
            conversation_id, message_ids, _ = self.seed_index_fixture(con)
            cursor = None
            for expected in (message_ids[:2], message_ids[2:4]):
                query = {"limit": ["2"]}
                if cursor:
                    query["cursor"] = [cursor]
                statements = []
                con.set_trace_callback(statements.append)
                _, _, page = decoded(conversation_routes._list_messages(
                    con, {"user_id": 1}, conversation_id, query,
                ))
                con.set_trace_callback(None)
                self.assertEqual([item["message_id"] for item in page["items"]], expected)
                self.assert_index_plan(con, next(
                    q for q in statements if q.startswith("SELECT message_id,")
                ), {"conversation_messages": "idx_conversation_messages_conversation_message"})
                cursor = page["next_cursor"]

    def test_transcript_prompt_windows_share_message_page_index_without_sorts(self) -> None:
        with closing(self.connect()) as con:
            conversation_id, message_ids, _ = self.seed_index_fixture(con)
            con.execute(
                "INSERT INTO conversation_messages "
                "(conversation_id,sender_kind,sender_ref,message_kind,body,"
                "idempotency_key,request_hash,state,completed_at) "
                "VALUES (?,'engine','fixture','notice','not a prompt',"
                "'notice','notice','completed',datetime('now'))", (conversation_id,),
            )
            con.commit()
            cursor = None
            for expected in (message_ids[25:], message_ids[5:25], message_ids[:5]):
                statements = []
                con.set_trace_callback(statements.append)
                page = conversation_routes._transcript_projection(
                    con, conversation_id, owner_user_id=1, cursor=cursor,
                )
                con.set_trace_callback(None)
                self.assertEqual([
                    item["message_id"] for item in page["items"] if item["kind"] == "user"
                ], expected)
                self.assert_index_plan(con, next(
                    q for q in statements if q.startswith("WITH ranked AS ( SELECT message_id,")
                ), {"conversation_messages": "idx_conversation_messages_conversation_message"})
                cursor = page["older_cursor"]
            self.assertIsNone(cursor)

    def test_accepted_queue_receipt_seeks_earliest_sequence_without_sort(self) -> None:
        with closing(self.connect()) as con:
            conversation_id, message_ids, sequence = self.seed_index_fixture(con)
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id) "
                "VALUES (?,?,'message.accepted','{\"queue_position\":99}',?)",
                (conversation_id, sequence + 1, message_ids[0]),
            )
            con.commit()
            statements = []
            con.set_trace_callback(statements.append)
            position = conversation_routes._accepted_queue_position(con, message_ids[0])
            con.set_trace_callback(None)
            self.assertEqual(position, 0)  # The original receipt predates position 99.
            self.assertEqual(len(statements), 1)
            self.assert_index_plan(con, statements[0], {
                "conversation_events": "idx_conversation_events_message_type_sequence",
            })

    def test_stream_secrets_seek_runs_without_sort_and_preserve_redaction(self) -> None:
        with closing(self.connect()) as con:
            conversation_id, _, sequence = self.seed_index_fixture(con)
            con.execute(
                "UPDATE conversations SET harness_session_ref='native-before' "
                "WHERE conversation_id=?", (conversation_id,),
            )
            con.execute(
                "UPDATE conversation_runs SET harness_session_before='native-before',"
                "harness_session_after='native-after',runner_ref='native-runner' "
                "WHERE conversation_id=?", (conversation_id,),
            )
            con.execute(
                "UPDATE conversation_runs SET runner_ref='other-runner' "
                "WHERE conversation_id!=?", (conversation_id,),
            )
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload) VALUES "
                "(?,?,'run.unknown',?)",
                (conversation_id, sequence + 1, json.dumps({
                    "detail": "native-before native-after native-runner other-runner",
                })),
            )
            con.commit()
        statements = []
        reader = self.connect()
        reader.set_trace_callback(statements.append)
        with mock.patch.object(conversation_routes, "_db", return_value=reader):
            events = conversation_routes._event_batch(conversation_id, sequence)
        self.assertEqual(events[0]["payload"]["detail"],
                         "[redacted] [redacted] [redacted] other-runner")
        with closing(self.connect()) as con:
            details = self.assert_index_plan(con, next(
                q for q in statements if q.startswith("SELECT harness_session_ref")
            ), {"conversation_runs": "idx_conversation_runs_conversation_run"})
            self.assertEqual(sum(
                detail.startswith("SEARCH conversation_runs ") for detail in details
            ), 3)

    def test_replay_and_watermarks_use_unique_autoindex_after_replay_index_drop(self) -> None:
        with closing(self.connect()) as con:
            conversation_id, _, sequence = self.seed_index_fixture(con)
            self.assertIsNone(con.execute(
                "SELECT 1 FROM sqlite_master WHERE name='idx_conversation_events_replay'",
            ).fetchone())
            statements = []
            con.set_trace_callback(statements.append)
            page = conversation_routes._transcript_projection(
                con, conversation_id, owner_user_id=1,
            )
            conversation_routes._append_event(con, conversation_id, "run.unknown", {})
            con.set_trace_callback(None)
            self.assertEqual(page["through_sequence"], sequence)
            con.commit()
        reader = self.connect()
        reader.set_trace_callback(statements.append)
        with mock.patch.object(conversation_routes, "_db", return_value=reader):
            events = conversation_routes._event_batch(conversation_id, sequence)
        self.assertEqual([event["sequence"] for event in events], [sequence + 1])
        queries = [q for q in statements if q.startswith((
            "SELECT COALESCE(MAX(sequence)", "SELECT sequence,event_type,",
        ))]
        self.assertEqual(len(queries), 3)
        with closing(self.connect()) as con:
            for statement in queries:
                self.assert_index_plan(con, statement, {
                    "conversation_events": "sqlite_autoindex_conversation_events_1",
                })

    def test_filtered_history_pages_bind_scope_and_exclude_other_owners(self) -> None:
        with closing(self.connect()) as con:
            recent = [
                self.seed_conversation(
                    con,
                    number=number,
                    activity=f"2026-07-30 14:{number:02d}:00",
                )
                for number in range(25)
            ]
            starred = [
                self.seed_conversation(
                    con,
                    number=100 + number,
                    starred=True,
                    activity=f"2026-07-29 09:{number:02d}:00",
                )
                for number in range(3)
            ]
            other_owner = self.seed_conversation(
                con,
                number=999,
                owner_user_id=2,
                starred=True,
                activity="2026-07-31 23:59:00",
            )
            con.commit()

        status, _, first = self.request(
            "GET",
            "/api/conversations?shell_id=1&starred=false&limit=20",
        )
        self.assertEqual(status, 200, first)
        self.assertEqual(len(first["items"]), 20)
        self.assertEqual(
            [item["conversation_id"] for item in first["items"]],
            list(reversed(recent[5:])),
        )
        self.assertTrue(all(not item["starred"] for item in first["items"]))
        self.assertIsInstance(first["next_cursor"], str)
        self.assertGreater(len(first["next_cursor"]), 10)
        self.assertNotIn(other_owner, {
            item["conversation_id"] for item in first["items"]
        })

        with closing(self.connect()) as con:
            con.execute(
                "UPDATE conversations SET starred=1 WHERE conversation_id=?",
                (recent[4],),
            )
            con.commit()
        status, _, second = self.request(
            "GET",
            "/api/conversations?shell_id=1&starred=false&limit=20"
            f"&cursor={first['next_cursor']}",
        )
        self.assertEqual(status, 200, second)
        self.assertEqual(
            [item["conversation_id"] for item in second["items"]],
            list(reversed(recent[:4])),
        )
        self.assertIsNone(second["next_cursor"])

        status, _, pinned = self.request(
            "GET",
            "/api/conversations?shell_id=1&starred=true&limit=2",
        )
        self.assertEqual(status, 200, pinned)
        self.assertEqual(
            [item["conversation_id"] for item in pinned["items"]],
            [recent[4], starred[2]],
        )
        self.assertEqual(len(pinned["items"]), 2)
        self.assertTrue(all(item["starred"] for item in pinned["items"]))
        self.assertIsInstance(pinned["next_cursor"], str)
        self.assertGreater(len(pinned["next_cursor"]), 10)

        status, _, wrong_scope = self.request(
            "GET",
            "/api/conversations?shell_id=1&starred=true&limit=20"
            f"&cursor={first['next_cursor']}",
        )
        self.assertEqual(status, 422, wrong_scope)
        self.assertEqual(wrong_scope["error"]["code"], "CURSOR_INVALID")

    def test_history_boolean_validation_and_open_state_compatibility(self) -> None:
        with closing(self.connect()) as con:
            idle_id = self.seed_conversation(
                con,
                number=1,
                state="idle",
                activity="2026-07-30 12:02:00",
            )
            closed_id = self.seed_conversation(
                con,
                number=2,
                state="closed",
                activity="2026-07-30 12:01:00",
            )
            con.commit()

        for query in (
            "starred=TRUE",
            "starred=1",
            "starred=",
            "starred=true&starred=false",
            "open=yes",
            "open=true&open=true",
            "mode=normal",
        ):
            with self.subTest(query=query):
                status, _, error = self.request(
                    "GET", f"/api/conversations?{query}"
                )
                self.assertEqual(status, 422, error)
                self.assertEqual(error["error"]["code"], "VALIDATION_ERROR")

        status, _, open_page = self.request(
            "GET", "/api/conversations?open=true&state=idle"
        )
        self.assertEqual(status, 200, open_page)
        self.assertEqual(
            [item["conversation_id"] for item in open_page["items"]],
            [idle_id],
        )
        status, _, closed_page = self.request(
            "GET", "/api/conversations?open=false&state=closed"
        )
        self.assertEqual(status, 200, closed_page)
        self.assertEqual(
            [item["conversation_id"] for item in closed_page["items"]],
            [closed_id],
        )
        for query in ("open=true&state=closed", "open=false&state=running"):
            with self.subTest(query=query):
                status, _, error = self.request(
                    "GET", f"/api/conversations?{query}"
                )
                self.assertEqual(status, 422, error)
                self.assertEqual(error["error"]["code"], "VALIDATION_ERROR")

    def test_filtered_history_uses_the_existing_shell_activity_index(self) -> None:
        with closing(self.connect()) as con:
            for number in range(60):
                self.seed_conversation(
                    con,
                    number=number,
                    starred=number % 9 == 0,
                    activity=f"2026-07-{1 + number % 28:02d} 12:00:00",
                )
            con.commit()
            details = [
                str(row["detail"])
                for row in con.execute(
                    "EXPLAIN QUERY PLAN "
                    "SELECT c.conversation_id FROM conversations c "
                    "WHERE c.owner_user_id=? AND c.shell_id=? AND c.starred=? "
                    "ORDER BY c.last_activity_at DESC,c.conversation_id DESC "
                    "LIMIT ?",
                    (1, 1, 0, 21),
                ).fetchall()
            ]

        self.assertTrue(any(
            "idx_conversations_shell_activity" in detail
            for detail in details
        ), details)
        self.assertFalse(any(
            "USE TEMP B-TREE" in detail or detail.startswith("SCAN c")
            for detail in details
        ), details)

    def test_large_transcript_fixture_materializes_deltas_at_one_watermark(
        self,
    ) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=700,
                state="closed",
            )
            message_ids, through_sequence = self.seed_transcript(
                con,
                conversation_id=conversation_id,
            )
            source_rows = con.execute(
                "SELECT COUNT(*) FROM conversation_events "
                "WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
            con.commit()

        status, headers, transcript = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )
        self.assertEqual(status, 200, transcript)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(transcript["conversation_id"], conversation_id)
        self.assertEqual(transcript["projection_version"], 3)
        self.assertEqual(transcript["through_sequence"], through_sequence)
        self.assertEqual(transcript["truncation"], None)
        self.assertEqual(
            [
                (
                    item["item_id"],
                    item["kind"],
                    item["message_id"],
                    item["run_id"],
                )
                for item in transcript["items"]
            ],
            [
                (f"message:{message_ids[0]}", "user", message_ids[0], None),
                (
                    f"run:{transcript['items'][1]['run_id']}:assistant:0",
                    "assistant",
                    message_ids[0],
                    transcript["items"][1]["run_id"],
                ),
            ],
        )
        self.assertEqual(transcript["items"][1]["text"], "x" * 4000)
        self.assertEqual(source_rows, 4003)
        self.assertNotIn("assistant.delta", json.dumps(transcript))

        with closing(self.connect()) as con:
            self.assertEqual(
                con.execute(
                    "SELECT COUNT(*) FROM conversation_events "
                    "WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()[0],
                source_rows,
            )

    def test_transcript_pages_twenty_complete_turns_with_scoped_cursors(
        self,
    ) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=704,
                state="closed",
            )
            other_conversation_id = self.seed_conversation(
                con,
                number=705,
                state="closed",
            )
            foreign_conversation_id = self.seed_conversation(
                con,
                number=706,
                owner_user_id=2,
                state="closed",
            )
            self.seed_transcript(
                con,
                conversation_id=conversation_id,
                turns=45,
                deltas_per_turn=1,
            )
            con.commit()

        pages = []
        cursor = None
        for expected_prompts in (
            [f"prompt {index}" for index in range(25, 45)],
            [f"prompt {index}" for index in range(5, 25)],
            [f"prompt {index}" for index in range(5)],
        ):
            suffix = f"?cursor={cursor}" if cursor else ""
            status, _, transcript = self.request(
                "GET",
                f"/api/conversations/{conversation_id}/transcript{suffix}",
            )
            self.assertEqual(status, 200, transcript)
            users = [
                item for item in transcript["items"] if item["kind"] == "user"
            ]
            assistants = [
                item
                for item in transcript["items"]
                if item["kind"] == "assistant"
            ]
            self.assertEqual([item["text"] for item in users], expected_prompts)
            self.assertEqual(len(assistants), len(expected_prompts))
            self.assertEqual(
                [item["message_id"] for item in assistants],
                [item["message_id"] for item in users],
            )
            self.assertTrue(all(item["text"] == "x" for item in assistants))
            pages.append({item["message_id"] for item in users})
            cursor = transcript["older_cursor"]

        self.assertIsNone(cursor)
        self.assertEqual(len(set().union(*pages)), 45)
        self.assertTrue(all(pages[left].isdisjoint(pages[right])
                            for left in range(3)
                            for right in range(left + 1, 3)))

        first_status, _, first_page = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )
        self.assertEqual(first_status, 200, first_page)
        scoped_cursor = first_page["older_cursor"]
        for path in (
            (
                f"/api/conversations/{other_conversation_id}/transcript"
                f"?cursor={scoped_cursor}"
            ),
            (
                f"/api/conversations/{conversation_id}/transcript"
                f"?cursor={scoped_cursor}&cursor={scoped_cursor}"
            ),
            f"/api/conversations/{conversation_id}/transcript?cursor=not-a-cursor",
        ):
            with self.subTest(path=path):
                status, _, error = self.request("GET", path)
                self.assertEqual(status, 422, error)
                self.assertEqual(error["error"]["code"], "CURSOR_INVALID")

        status, _, error = self.request(
            "GET",
            f"/api/conversations/{foreign_conversation_id}/transcript"
            f"?cursor={scoped_cursor}",
        )
        self.assertEqual(status, 404, error)
        self.assertEqual(error["error"]["code"], "CONVERSATION_NOT_FOUND")

    def test_transcript_attaches_exact_context_tokens_to_assistant_only(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=701,
                state="closed",
            )
            _message_id, _run_id, _through = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=(
                    ("assistant.delta", {"text": "answer"}),
                    ("tool.started", {"tool_ref": "tool-1", "name": "Shell"}),
                    (
                        "usage",
                        {
                            "tokens": {
                                "input_tokens": 10000,
                                "output_tokens": 345,
                                "cache_read_tokens": 2000,
                                "cache_write_tokens": 0,
                            }
                        },
                    ),
                ),
            )
            con.commit()

        status, _, transcript = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )

        self.assertEqual(status, 200, transcript)
        self.assertEqual(len(transcript["items"]), 2)
        user, assistant = transcript["items"]
        self.assertEqual(user["kind"], "user")
        self.assertNotIn("context_tokens", user)
        self.assertEqual(assistant["kind"], "assistant")
        self.assertEqual(assistant["text"], "answer")
        self.assertEqual(assistant["context_tokens"], 12345)

    def test_reasoning_and_answer_deltas_remain_distinct_ordered_segments(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=702,
                state="closed",
            )
            _message_id, run_id, _through = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=(
                    ("assistant.delta", {"text": "answer one", "segment": "answer"}),
                    ("assistant.delta", {"text": "reason ", "segment": "reasoning"}),
                    ("assistant.delta", {"text": "continued", "segment": "reasoning"}),
                    ("assistant.delta", {"text": "answer two", "segment": "answer"}),
                ),
            )
            con.commit()

        status, _, transcript = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )

        self.assertEqual(status, 200, transcript)
        assistants = [
            item for item in transcript["items"] if item["kind"] == "assistant"
        ]
        self.assertEqual(
            [
                (
                    item["item_id"],
                    item["segment"],
                    item["text"],
                    item["first_sequence"],
                    item["last_sequence"],
                )
                for item in assistants
            ],
            [
                (f"run:{run_id}:assistant:0", "answer", "answer one", 3, 3),
                (f"run:{run_id}:assistant:4", "reasoning", "reason continued", 4, 5),
                (f"run:{run_id}:assistant:6", "answer", "answer two", 6, 6),
            ],
        )
        self.assertNotIn("reasoning", assistants[0]["text"])

    def test_unknown_assistant_segment_fails_closed_to_answer_rendering(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=703,
                state="closed",
            )
            self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=(("assistant.delta", {"text": "visible", "segment": "future"}),),
            )
            con.commit()

        status, _, transcript = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )

        self.assertEqual(status, 200, transcript)
        assistants = [
            item for item in transcript["items"] if item["kind"] == "assistant"
        ]
        self.assertEqual(len(assistants), 1)
        self.assertEqual(assistants[0]["segment"], "answer")
        self.assertEqual(assistants[0]["text"], "visible")

    def test_segmented_plain_prose_keeps_one_stable_anchor_zero_item(self) -> None:
        self.assert_historical_segment_trace("plain_prose")

    def test_segmented_prose_tool_prose_has_exact_items_ids_and_order(self) -> None:
        self.assert_historical_segment_trace("prose_tool_prose")

    def test_segmented_multiple_tools_use_only_the_latest_boundary(self) -> None:
        self.assert_historical_segment_trace("multiple_tools")

    def test_segmented_tool_before_prose_creates_no_empty_bubble(self) -> None:
        self.assert_historical_segment_trace("tool_before_prose")

    def test_segmented_actionable_pauses_remain_between_assistant_items(self) -> None:
        self.assert_historical_segment_trace("permission_and_input_pauses")

    def test_segmented_pending_boundary_snapshot_carries_active_cursor(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=711,
                state="running",
            )
            _message_id, run_id, through = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=PENDING_BOUNDARY_TRACE,
                active=True,
            )
            con.commit()

        status, _, transcript = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )
        self.assertEqual(status, 200, transcript)
        self.assertEqual(transcript["through_sequence"], through)
        self.assertEqual(transcript["assistant_cursor"], {
            "run_id": run_id,
            "segment_anchor_sequence": 5,
        })

    def test_segmented_fresh_run_cursor_does_not_leak_prior_run_boundary(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=712,
                state="running",
            )
            _message_id, _old_run_id, through = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=PENDING_BOUNDARY_TRACE,
                body="earlier tool turn",
            )
            _message_id, active_run_id, through = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=(("assistant.delta", {"text": "fresh prose"}),),
                active=True,
                body="fresh boundary-free turn",
                start_sequence=through,
            )
            con.commit()

        status, _, transcript = self.request(
            "GET",
            f"/api/conversations/{conversation_id}/transcript",
        )
        self.assertEqual(status, 200, transcript)
        self.assertEqual(transcript["through_sequence"], through)
        self.assertEqual(transcript["assistant_cursor"], {
            "run_id": active_run_id,
            "segment_anchor_sequence": 0,
        })

    def test_segmented_cursor_uses_full_prefix_when_boundary_is_source_capped(
        self,
    ) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=713,
                state="running",
            )
            events = (*PENDING_BOUNDARY_TRACE, ("usage.updated", {"tokens": 3}))
            _message_id, run_id, through = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=events,
                active=True,
            )
            con.commit()
            transcript = conversation_routes._transcript_projection(
                con,
                conversation_id,
                owner_user_id=1,
                limits=conversation_routes.TranscriptLimits(
                    max_turns=200,
                    max_source_events=1,
                    max_source_bytes=1_000_000,
                    max_response_bytes=1_000_000,
                ),
            )

        self.assertEqual(transcript["through_sequence"], through)
        self.assertEqual(transcript["assistant_cursor"], {
            "run_id": run_id,
            "segment_anchor_sequence": 5,
        })

    def test_segmented_terminal_suffix_omits_incomplete_boundary_evidence(
        self,
    ) -> None:
        trace = next(
            item
            for item in HISTORICAL_SEGMENT_TRACES
            if item["name"] == "prose_tool_prose"
        )
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=714,
                state="closed",
            )
            self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=trace["events"],
            )
            source_rows = con.execute(
                "SELECT COUNT(*) FROM conversation_events "
                "WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
            con.commit()
            transcript = conversation_routes._transcript_projection(
                con,
                conversation_id,
                owner_user_id=1,
                limits=conversation_routes.TranscriptLimits(
                    max_turns=200,
                    max_source_events=3,
                    max_source_bytes=1_000_000,
                    max_response_bytes=1_000_000,
                ),
            )
            retained_source_rows = con.execute(
                "SELECT COUNT(*) FROM conversation_events "
                "WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]

        self.assertEqual(transcript["items"], [])
        self.assertEqual(transcript["truncation"]["reason"], "source_event_limit")
        self.assertEqual(retained_source_rows, source_rows)

    def test_segmented_terminal_suffix_is_omitted_with_active_sibling(
        self,
    ) -> None:
        trace = next(
            item
            for item in HISTORICAL_SEGMENT_TRACES
            if item["name"] == "prose_tool_prose"
        )
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=715,
                state="running",
            )
            message_id, terminal_run_id, sequence = self.seed_segmented_trace(
                con,
                conversation_id=conversation_id,
                events=trace["events"],
            )
            active_run = con.execute(
                "INSERT INTO conversation_runs "
                "(conversation_id,shell_id,trigger_message_id,attempt,lease_owner,"
                "lease_expires_at,state,started_at) "
                "VALUES (?,1,?,2,'fixture','2026-07-30 13:00:00','running',"
                "'2026-07-30 12:02:00')",
                (conversation_id, message_id),
            )
            active_run_id = int(active_run.lastrowid)
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'run.failed',?,?,?)",
                (
                    conversation_id,
                    sequence + 1,
                    json.dumps({"error_code": "FIXTURE_TERMINAL_FAILURE"}),
                    message_id,
                    terminal_run_id,
                ),
            )
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'message.accepted',?,?,NULL)",
                (
                    conversation_id,
                    sequence + 2,
                    json.dumps({"text": "trace prompt", "attempt": 2}),
                    message_id,
                ),
            )
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'run.started','{}',?,?)",
                (conversation_id, sequence + 3, message_id, active_run_id),
            )
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload,message_id,run_id) "
                "VALUES (?,?,'assistant.delta',?,?,?)",
                (
                    conversation_id,
                    sequence + 4,
                    json.dumps({"text": "active suffix"}),
                    message_id,
                    active_run_id,
                ),
            )
            con.execute(
                "UPDATE conversations SET state='running' WHERE conversation_id=?",
                (conversation_id,),
            )
            con.commit()
            transcript = conversation_routes._transcript_projection(
                con,
                conversation_id,
                owner_user_id=1,
                limits=conversation_routes.TranscriptLimits(
                    max_turns=200,
                    max_source_events=5,
                    max_source_bytes=1_000_000,
                    max_response_bytes=1_000_000,
                ),
            )

        self.assertEqual(
            [
                (item["item_id"], item["kind"], item.get("text"))
                for item in transcript["items"]
            ],
            [
                (f"message:{message_id}", "user", "trace prompt"),
                (
                    f"run:{active_run_id}:assistant:0",
                    "assistant",
                    "active suffix",
                ),
            ],
        )
        self.assertFalse(any(
            item.get("run_id") == terminal_run_id
            for item in transcript["items"]
        ))
        self.assertEqual(transcript["truncation"]["reason"], "source_event_limit")
        self.assertEqual(transcript["assistant_cursor"], {
            "run_id": active_run_id,
            "segment_anchor_sequence": 0,
        })

    def test_transcript_caps_are_injected_explicit_and_never_mutate_sources(
        self,
    ) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=701,
                state="closed",
            )
            self.seed_transcript(
                con,
                conversation_id=conversation_id,
                turns=3,
                deltas_per_turn=12,
                delta_text="é" * 20,
            )
            source_rows = con.execute(
                "SELECT COUNT(*) FROM conversation_events "
                "WHERE conversation_id=?",
                (conversation_id,),
            ).fetchone()[0]
            con.commit()

            cases = (
                (
                    "turn_limit",
                    conversation_routes.TranscriptLimits(
                        max_turns=1,
                        max_source_events=1000,
                        max_source_bytes=1_000_000,
                        max_response_bytes=1_000_000,
                    ),
                ),
                (
                    "source_event_limit",
                    conversation_routes.TranscriptLimits(
                        max_turns=200,
                        max_source_events=10,
                        max_source_bytes=1_000_000,
                        max_response_bytes=1_000_000,
                    ),
                ),
                (
                    "source_byte_limit",
                    conversation_routes.TranscriptLimits(
                        max_turns=200,
                        max_source_events=1000,
                        max_source_bytes=400,
                        max_response_bytes=1_000_000,
                    ),
                ),
                (
                    "response_byte_limit",
                    conversation_routes.TranscriptLimits(
                        max_turns=200,
                        max_source_events=1000,
                        max_source_bytes=1_000_000,
                        max_response_bytes=1400,
                    ),
                ),
            )
            for reason, limits in cases:
                with self.subTest(reason=reason):
                    projected = conversation_routes._transcript_projection(
                        con,
                        conversation_id,
                        owner_user_id=1,
                        limits=limits,
                    )
                    encoded = json.dumps(
                        projected,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ).encode()
                    self.assertLessEqual(len(encoded), limits.max_response_bytes)
                    self.assertEqual(projected["truncation"]["reason"], reason)
                    self.assertGreaterEqual(
                        projected["truncation"]["omitted_source_event_count"],
                        0,
                    )
                    self.assertNotIn("assistant.delta", encoded.decode())

            self.assertEqual(
                con.execute(
                    "SELECT COUNT(*) FROM conversation_events "
                    "WHERE conversation_id=?",
                    (conversation_id,),
                ).fetchone()[0],
                source_rows,
            )

    def test_snapshot_race_replays_the_post_watermark_event_exactly_once(
        self,
    ) -> None:
        with closing(self.connect()) as setup:
            conversation_id = self.seed_conversation(
                setup,
                number=702,
                state="closed",
            )
            _message_ids, through_sequence = self.seed_transcript(
                setup,
                conversation_id=conversation_id,
                deltas_per_turn=3,
            )
            setup.commit()

        reader = conversation_routes.db_driver.connect(str(self.db_path))
        self.addCleanup(reader.close)
        writer = sqlite3.connect(self.db_path)
        writer.execute("PRAGMA foreign_keys=ON")
        self.addCleanup(writer.close)
        inserted = False

        def insert_after_watermark(statement: str) -> None:
            nonlocal inserted
            if (
                inserted
                or not statement.startswith("WITH ranked AS")
                or "FROM conversation_messages" not in statement
            ):
                return
            inserted = True
            writer.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload) "
                "VALUES (?,?,'run.unknown',?)",
                (
                    conversation_id,
                    through_sequence + 1,
                    json.dumps({"detail": "committed after snapshot"}),
                ),
            )
            writer.commit()

        reader.set_trace_callback(insert_after_watermark)
        projection = conversation_routes._transcript_projection(
            reader,
            conversation_id,
            owner_user_id=1,
        )
        reader.set_trace_callback(None)
        self.assertTrue(inserted)
        self.assertEqual(projection["through_sequence"], through_sequence)
        self.assertNotIn(
            "committed after snapshot",
            json.dumps(projection),
        )

        replay = conversation_routes._event_batch(
            conversation_id,
            projection["through_sequence"],
        )
        self.assertEqual(
            [
                (
                    event["sequence"],
                    event["event_type"],
                    event["payload"]["detail"],
                )
                for event in replay
            ],
            [
                (
                    through_sequence + 1,
                    "run.unknown",
                    "committed after snapshot",
                )
            ],
        )

    def test_transcript_run_probes_seek_instead_of_scanning_other_chats(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(con, number=710, state="closed")
            self.seed_transcript(
                con, conversation_id=conversation_id, turns=20, deltas_per_turn=10,
            )
            con.commit()
            original = conversation_routes._transcript_projection(
                con, conversation_id, owner_user_id=1,
            )
            other = self.seed_conversation(con, number=711, state="closed")
            self.seed_transcript(
                con, conversation_id=other, turns=5, deltas_per_turn=2000,
            )
            con.commit()
            statements = []
            con.set_trace_callback(statements.append)
            projected = conversation_routes._transcript_projection(
                con, conversation_id, owner_user_id=1,
            )
            con.set_trace_callback(None)
            self.assertEqual(projected, original)
            run_query = next(q for q in statements if q.startswith("SELECT r.run_id"))
            plan = [row[3] for row in con.execute("EXPLAIN QUERY PLAN " + run_query)]
            for alias in ("evidence_count", "boundary"):
                self.assertTrue(any(
                    f"SEARCH {alias} USING COVERING INDEX "
                    "idx_conversation_events_run_type_sequence" in detail
                    for detail in plan
                ), plan)

    def test_snapshot_projection_uses_one_fixed_five_read_view(self) -> None:
        with closing(self.connect()) as con:
            conversation_id = self.seed_conversation(
                con,
                number=703,
                state="closed",
            )
            self.seed_transcript(
                con,
                conversation_id=conversation_id,
                turns=2,
                deltas_per_turn=10,
            )
            con.commit()
            statements: list[str] = []
            con.set_trace_callback(statements.append)
            projection = conversation_routes._transcript_projection(
                con,
                conversation_id,
                owner_user_id=1,
            )
            con.set_trace_callback(None)

        reads = [
            statement
            for statement in statements
            if statement.startswith(("SELECT", "WITH"))
        ]
        self.assertEqual(len(reads), 5, reads)
        self.assertEqual(
            sum(statement == "BEGIN" for statement in statements),
            1,
        )
        self.assertEqual(
            sum(statement == "ROLLBACK" for statement in statements),
            1,
        )
        self.assertEqual(len(projection["items"]), 4)

    def test_sse_reconnect_advances_past_the_snapshot_bootstrap(self) -> None:
        query = {"after": ["4003"]}
        self.assertEqual(
            conversation_routes._after_sequence(
                query,
                {"Last-Event-ID": "4010"},
            ),
            4010,
        )
        self.assertEqual(
            conversation_routes._after_sequence(
                {"after": ["4010"]},
                {"Last-Event-ID": "4003"},
            ),
            4010,
        )
        with self.assertRaises(conversation_routes.ApiError) as invalid:
            conversation_routes._after_sequence(
                {"cursor": ["opaque"], "after": ["4003"]},
                {"Last-Event-ID": "4010"},
            )
        self.assertEqual(invalid.exception.code, "CURSOR_INVALID")


class ConversationEventStreamTest(ConversationApiCase):
    def test_replay_then_live_sse_redacts_native_session_fields(self) -> None:
        conversation_id = self.create()["conversation_id"]

        async def exercise():
            writer = _DisconnectingWriter()
            task = asyncio.create_task(
                conversation_routes.stream_events(
                    "GET",
                    f"/api/conversations/{conversation_id}/events?after=1",
                    self.headers(),
                    writer,
                )
            )
            await asyncio.wait_for(writer.head_written.wait(), timeout=2)
            con = self.connect()
            con.execute(
                "UPDATE conversations SET harness_session_ref=? "
                "WHERE conversation_id=?",
                ("native-secret", conversation_id),
            )
            con.execute(
                "INSERT INTO conversation_events "
                "(conversation_id,sequence,event_type,payload) "
                "VALUES (?,2,'session.started',?)",
                (
                    conversation_id,
                    json.dumps(
                        {
                            "status": "ready",
                            "session_ref": "native-secret",
                            "detail": "session native-secret failed",
                            "access_token": "credential-secret",
                            "nested": {"threadId": "also-secret", "safe": True},
                        }
                    ),
                ),
            )
            con.commit()
            con.close()
            conversation_events.notify(conversation_id)
            await asyncio.wait_for(task, timeout=2)
            return bytes(writer.body), writer.closed

        body, closed = asyncio.run(exercise())
        self.assertTrue(closed)
        self.assertNotIn(conversation_id, conversation_events._ACTIVE)
        self.assertIn(b"Content-Type: text/event-stream", body)
        self.assertIn(b"id: 2", body)
        self.assertIn(b"event: session.started", body)
        self.assertIn(b'"status":"ready"', body)
        self.assertIn(b'"safe":true', body)
        self.assertIn(b"session [redacted] failed", body)
        self.assertNotIn(b"native-secret", body)
        self.assertNotIn(b"also-secret", body)
        self.assertNotIn(b"credential-secret", body)

    def test_commit_between_replay_query_and_wait_wakes_stream(self) -> None:
        conversation_id = self.create()["conversation_id"]
        query = conversation_routes._event_batch
        committed = False

        def query_then_commit(chat_id, after):
            nonlocal committed
            events = query(chat_id, after)
            if not committed:
                self.assertEqual(events, [])
                con = self.connect()
                try:
                    con.execute(
                        "INSERT INTO conversation_events "
                        "(conversation_id,sequence,event_type,payload) "
                        "VALUES (?,2,'session.started','{}')",
                        (conversation_id,),
                    )
                    con.commit()
                finally:
                    con.close()
                conversation_events.notify(conversation_id)
                committed = True
            return events

        async def exercise():
            writer = _DisconnectingWriter()
            with mock.patch.object(
                conversation_routes, "_event_batch", side_effect=query_then_commit
            ):
                await asyncio.wait_for(
                    conversation_routes.stream_events(
                        "GET",
                        f"/api/conversations/{conversation_id}/events?after=1",
                        self.headers(),
                        writer,
                    ),
                    timeout=2,
                )
            self.assertTrue(writer.closed)
            self.assertIn(b"id: 2", writer.body)
            self.assertNotIn(conversation_id, conversation_events._ACTIVE)

        asyncio.run(exercise())

    def test_cancelled_idle_stream_releases_subscription_and_waiter(self) -> None:
        conversation_id = self.create()["conversation_id"]

        async def exercise():
            writer = _DisconnectingWriter()
            loop = asyncio.get_running_loop()
            waiting = asyncio.Event()
            returned = asyncio.Event()
            wait = conversation_events.Subscription.wait

            def observed_wait(subscription, after, timeout):
                loop.call_soon_threadsafe(waiting.set)
                try:
                    return wait(subscription, after, timeout)
                finally:
                    loop.call_soon_threadsafe(returned.set)

            with mock.patch.object(conversation_events.Subscription, "wait", observed_wait):
                task = asyncio.create_task(
                    conversation_routes.stream_events(
                        "GET",
                        f"/api/conversations/{conversation_id}/events?after=1",
                        self.headers(),
                        writer,
                    )
                )
                try:
                    await asyncio.wait_for(waiting.wait(), timeout=2)
                    self.assertIn(conversation_id, conversation_events._ACTIVE)
                finally:
                    task.cancel()
                    await task
                await asyncio.wait_for(returned.wait(), timeout=2)
            self.assertTrue(writer.closed)
            self.assertNotIn(conversation_id, conversation_events._ACTIVE)

        asyncio.run(exercise())

    def test_stream_authorization_errors_use_uniform_envelope(self) -> None:
        conversation_id = self.create()["conversation_id"]

        async def exercise():
            writer = _DisconnectingWriter()
            handled = await conversation_routes.stream_events(
                "GET",
                f"/api/conversations/{conversation_id}/events",
                self.headers(extra={"Authorization": "Bearer stale"}),
                writer,
            )
            return handled, bytes(writer.body)

        handled, body = asyncio.run(exercise())
        self.assertTrue(handled)
        payload = body.split(b"\r\n\r\n", 1)[1]
        self.assertEqual(json.loads(payload)["error"]["code"], "UNAUTHORIZED")


if __name__ == "__main__":
    unittest.main()
