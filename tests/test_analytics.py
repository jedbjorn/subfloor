#!/usr/bin/env python3
"""Tests for token & session analytics (doc #11) — parsers, collector, API.

Covers the load-bearing hazards the spec calls out by name:
  • claude usage duplication — the same usage object repeats per content-block
    line, and resume/fork copies lines into new files: dedupe by message.id
    must hold in-file AND cross-file.
  • upsert idempotency — (harness, ref, model) is the natural key, and model
    is NULL on no_usage rows, where SQLite UNIQUE treats NULLs as distinct:
    a re-sweep must refresh in place, never duplicate.
  • codex subset rules — input ⊇ cached_input (fresh = difference), reasoning
    is inside output (informational, never added).
  • attribution — worktree cwd → shell, archive time-windows, ambiguity and
    unknown cwds stay NULL.

Run:
    python3 tests/test_analytics.py
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

ENGINE = Path(__file__).resolve().parents[1] / ".super-coder"
SCHEMA = ENGINE / "schema.sql"
MIGRATIONS = ENGINE / "migrations"

sys.path.insert(0, str(ENGINE / "scripts"))
sys.path.insert(0, str(ENGINE / "api"))
import analytics  # noqa: E402
import server
from token_parsers import claude as p_claude  # noqa: E402
from token_parsers import codex as p_codex  # noqa: E402
from token_parsers import kimi as p_kimi  # noqa: E402
from token_parsers import opencode as p_opencode  # noqa: E402
from token_parsers import vibe as p_vibe


def build_engine_db(path: Path) -> None:
    con = sqlite3.connect(path)
    con.executescript(SCHEMA.read_text())
    for p in sorted(MIGRATIONS.glob("*.sql")):
        con.executescript(p.read_text())
    con.execute("INSERT INTO users (user_id, username, is_active) VALUES (1, 'T', 1)")
    con.execute(
        "INSERT INTO shells (shell_id, display_name, shortname, mandate, system_prompt, "
        "user_id, is_shared, has_identity, bootstrapped, flavor, api_key) "
        "VALUES (1, 'Admin', 'adm', 'test', 'sp', 1, 0, 1, 0, 'admin', 'tok-a')")
    con.execute(
        "INSERT INTO shells (shell_id, display_name, shortname, mandate, system_prompt, "
        "user_id, is_shared, has_identity, bootstrapped, flavor, api_key) "
        "VALUES (2, 'Dev', 'dev1', 'test', 'sp', 1, 0, 1, 0, 'dev', 'tok-d')")
    con.commit()
    con.close()


def usage_line(mid: str, model: str = "claude-fable-5", cwd: str = "/repo",
               ts: str = "2026-07-19T10:00:00Z", inp: int = 100) -> str:
    return json.dumps({
        "type": "assistant", "cwd": cwd, "timestamp": ts,
        "message": {"id": mid, "model": model,
                    "usage": {"input_tokens": inp, "output_tokens": 10,
                              "cache_read_input_tokens": 20,
                              "cache_creation_input_tokens": 5}}})


def user_line(text: str, cwd: str = "/repo", ts: str = "2026-07-19T09:59:00Z") -> str:
    return json.dumps({"type": "user", "cwd": cwd, "timestamp": ts,
                       "message": {"role": "user", "content": text}})


class ClaudeParserTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.repo = self.tmp / "myrepo"
        self.repo.mkdir()
        self.data = self.tmp / "claude-data"
        self.proj = self.data / p_claude._encode(str(self.repo))
        self.proj.mkdir(parents=True)
        self._orig = p_claude.DATA_DIR
        p_claude.DATA_DIR = self.data

    def tearDown(self):
        p_claude.DATA_DIR = self._orig

    def sweep(self, since=lambda ref: None, cache=None):
        return p_claude.sweep(self.repo, since, lambda m: None, cache=cache)

    def test_in_file_dedupe_and_title(self):
        # the same message.id on 3 content-block lines counts ONCE
        cwd = str(self.repo)
        (self.proj / "a.jsonl").write_text("\n".join(
            [user_line("fix the bug", cwd)] + [usage_line("m1", cwd=cwd)] * 3))
        rows = self.sweep()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["input_tokens"], 100)
        self.assertEqual(rows[0]["cache_write_tokens"], 5)
        self.assertEqual(rows[0]["title"], "fix the bug")
        self.assertEqual(rows[0]["provider"], "anthropic")

    def test_cross_file_dedupe(self):
        # fork copies m1's line into b.jsonl; only b's fresh m2 may count there
        cwd = str(self.repo)
        a, b = self.proj / "a.jsonl", self.proj / "b.jsonl"
        a.write_text(usage_line("m1", cwd=cwd))
        b.write_text(usage_line("m1", cwd=cwd) + "\n" + usage_line("m2", cwd=cwd))
        os.utime(a, (1, 1))  # a is older — mtime order decides who owns m1
        by_ref = {r["harness_session_ref"]: r for r in self.sweep()}
        self.assertEqual(by_ref[str(a)]["input_tokens"], 100)
        self.assertEqual(by_ref[str(b)]["input_tokens"], 100)   # m2 only, not m1+m2

    def test_cwd_filter_and_no_usage(self):
        (self.proj / "other.jsonl").write_text(usage_line("mx", cwd="/elsewhere"))
        (self.proj / "empty.jsonl").write_text(user_line("hi", str(self.repo)))
        rows = self.sweep()
        self.assertEqual(len(rows), 1)  # /elsewhere filtered out
        self.assertEqual(rows[0]["status"], "no_usage")
        self.assertIsNone(rows[0]["model"])

    def test_dir_scoped_incremental_skip(self):
        (self.proj / "a.jsonl").write_text(usage_line("m1", cwd=str(self.repo)))
        self.assertEqual(len(self.sweep()), 1)
        far_future = 4102444800.0  # 2100-01-01 — newer than any file mtime
        self.assertEqual(self.sweep(since=lambda ref: far_future), [])

    def test_subagent_fold_into_parent(self):
        # subagent transcripts live at <uuid>/subagents/agent-*.jsonl — their
        # spend folds into the top-level session row; title from parent only
        cwd = str(self.repo)
        parent = self.proj / "f497716c.jsonl"
        parent.write_text(user_line("build the feature", cwd) + "\n"
                          + usage_line("m1", cwd=cwd))
        sub = self.proj / "f497716c/subagents"
        sub.mkdir(parents=True)
        (sub / "agent-a1.jsonl").write_text("\n".join([
            user_line("You are an implementer agent…", cwd),
            usage_line("m2", cwd=cwd),
            usage_line("m1", cwd=cwd),  # copy of the parent's id — dedupes
        ]))
        os.utime(parent, (1, 1))  # parent older: it owns m1
        rows = self.sweep()
        self.assertEqual(len(rows), 1)               # ONE row, not two
        r = rows[0]
        self.assertEqual(r["harness_session_ref"], str(parent))
        self.assertEqual(r["input_tokens"], 200)     # m1 + m2, m1 counted once
        self.assertEqual(r["title"], "build the feature")  # never the subagent prompt

    # ── parse cache (CC-145): grown files parse only their tail delta,
    #    unchanged files replay from cache without touching disk ──

    def test_cache_tail_append_never_rereads_head(self):
        cwd = str(self.repo)
        f = self.proj / "a.jsonl"
        f.write_text(usage_line("m1", cwd=cwd) + "\n")
        cache = {}
        self.assertEqual(self.sweep(cache=cache)[0]["input_tokens"], 100)
        # corrupt the head IN PLACE (same length): a full re-parse would lose
        # m1 and flag the garbage as a bad line — a tail parse sees neither
        size = f.stat().st_size
        with open(f, "r+b") as fh:
            fh.write(b"X" * (size - 1))
        with open(f, "ab") as fh:
            fh.write(usage_line("m2", cwd=cwd).encode() + b"\n")
        r = self.sweep(cache=cache)[0]
        self.assertEqual(r["input_tokens"], 200)   # m1 (cached) + m2 (tail)
        self.assertEqual(r["status"], "ok")        # head garbage never read

    def test_cache_unchanged_file_replays_without_read(self):
        cwd = str(self.repo)
        f = self.proj / "a.jsonl"
        f.write_text(usage_line("m1", cwd=cwd) + "\n")
        cache = {}
        self.sweep(cache=cache)
        st = f.stat()
        f.write_bytes(b"#" * st.st_size)                 # junk, same size…
        os.utime(f, (st.st_atime, st.st_mtime))          # …same mtime
        r = self.sweep(cache=cache)[0]                   # dir re-aggregates (since=None)
        self.assertEqual(r["input_tokens"], 100)         # state came from cache
        self.assertEqual(r["status"], "ok")

    def test_cache_shrunk_file_reparses_in_full(self):
        cwd = str(self.repo)
        f = self.proj / "a.jsonl"
        f.write_text(usage_line("m1", cwd=cwd) + "\n" + usage_line("m2", cwd=cwd) + "\n")
        cache = {}
        self.assertEqual(self.sweep(cache=cache)[0]["input_tokens"], 200)
        f.write_text(usage_line("m3", cwd=cwd, inp=70) + "\n")   # rewrite, smaller
        self.assertEqual(self.sweep(cache=cache)[0]["input_tokens"], 70)

    def test_cache_partial_tail_left_for_next_sweep(self):
        cwd = str(self.repo)
        f = self.proj / "a.jsonl"
        m2 = usage_line("m2", cwd=cwd, inp=50)
        f.write_text(usage_line("m1", cwd=cwd) + "\n" + m2[:20])  # live mid-append
        cache = {}
        r = self.sweep(cache=cache)[0]
        self.assertEqual(r["input_tokens"], 100)   # partial tail not counted…
        self.assertEqual(r["status"], "ok")        # …and not a "bad line" either
        with open(f, "ab") as fh:
            fh.write(m2[20:].encode() + b"\n")     # the append completes it
        self.assertEqual(self.sweep(cache=cache)[0]["input_tokens"], 150)

    def test_cache_identity_with_and_without(self):
        # the cache is an accelerator, never a source of truth: cached and
        # cacheless sweeps must return identical rows
        cwd = str(self.repo)
        a, b = self.proj / "a.jsonl", self.proj / "b.jsonl"
        a.write_text(usage_line("m1", cwd=cwd))
        b.write_text(usage_line("m1", cwd=cwd) + "\n" + usage_line("m2", cwd=cwd))
        os.utime(a, (1, 1))
        cache = {}
        self.sweep(cache=cache)                    # warm
        self.assertEqual(self.sweep(cache=cache), self.sweep(cache=None))


class CodexParserTest(unittest.TestCase):
    def test_subset_normalization(self):
        tmp = Path(tempfile.mkdtemp())
        repo = tmp / "r"
        repo.mkdir()
        day = tmp / "sessions/2026/07/19"
        day.mkdir(parents=True)
        f = day / "rollout-x.jsonl"
        lines = [
            json.dumps({"type": "session_meta", "timestamp": "2026-07-19T10:00:00Z",
                        "payload": {"cwd": str(repo), "model_provider": "openai"}}),
            json.dumps({"type": "turn_context", "payload": {"model": "gpt-5.5"}}),
            # cumulative totals — the LAST event wins, never the sum
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 500, "cached_input_tokens": 100,
                                      "output_tokens": 60, "reasoning_output_tokens": 15}}}}),
            json.dumps({"type": "event_msg", "timestamp": "2026-07-19T10:05:00Z",
                        "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 1000, "cached_input_tokens": 400,
                                      "output_tokens": 80, "reasoning_output_tokens": 20}}}}),
        ]
        f.write_text("\n".join(lines))
        orig = p_codex.DATA_DIR
        p_codex.DATA_DIR = tmp / "sessions"
        try:
            rows = p_codex.sweep(repo, lambda ref: None, lambda m: None)
        finally:
            p_codex.DATA_DIR = orig
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["input_tokens"], 600)       # 1000 − 400 cached
        self.assertEqual(r["cache_read_tokens"], 400)
        self.assertEqual(r["output_tokens"], 80)       # includes reasoning
        self.assertEqual(r["reasoning_tokens"], 20)    # informational
        self.assertEqual(r["model"], "gpt-5.5")

    def test_off_repo_bails_on_meta_line(self):
        # off-repo rollouts never earn a watermark row, so without the bail
        # the since gate re-admits them every sweep — the parse must stop at
        # the session_meta line, not read the (potentially huge) body
        tmp = Path(tempfile.mkdtemp())
        repo = tmp / "r"
        repo.mkdir()
        day = tmp / "sessions/2026/07/19"
        day.mkdir(parents=True)
        f = day / "rollout-y.jsonl"
        f.write_text("\n".join([
            json.dumps({"type": "session_meta", "payload": {"cwd": "/elsewhere"}}),
            json.dumps({"type": "event_msg", "payload": {"type": "token_count", "info": {
                "total_token_usage": {"input_tokens": 9, "output_tokens": 9}}}}),
        ]))
        self.assertEqual(p_codex._parse_file(f, lambda m: None, repo),
                         {"off_repo": True})
        orig = p_codex.DATA_DIR
        p_codex.DATA_DIR = tmp / "sessions"
        try:
            self.assertEqual(p_codex.sweep(repo, lambda ref: None, lambda m: None), [])
        finally:
            p_codex.DATA_DIR = orig


class KimiParserTest(unittest.TestCase):
    def test_multi_agent_sum_per_model(self):
        tmp = Path(tempfile.mkdtemp())
        repo = tmp / "r"
        repo.mkdir()
        sess = tmp / "sessions/wd_x/session_1"
        for agent in ("main", "agent-0"):
            (sess / "agents" / agent).mkdir(parents=True)
        (sess / "state.json").write_text(json.dumps({
            "createdAt": "2026-07-19T10:00:00Z", "updatedAt": "2026-07-19T10:30:00Z",
            "title": "swarm run", "workDir": str(repo)}))
        rec = {"type": "usage.record", "model": "kimi-code/k3",
               "usage": {"inputOther": 10, "output": 5, "inputCacheRead": 7,
                         "inputCacheCreation": 0}}
        (sess / "agents/main/wire.jsonl").write_text("\n".join([
            json.dumps({"type": "llm.request", "provider": "kimi", "model": "k3"}),
            json.dumps(rec)]))
        (sess / "agents/agent-0/wire.jsonl").write_text(json.dumps(rec))
        orig = p_kimi.DATA_DIR
        p_kimi.DATA_DIR = tmp / "sessions"
        try:
            rows = p_kimi.sweep(repo, lambda ref: None, lambda m: None)
        finally:
            p_kimi.DATA_DIR = orig
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["input_tokens"], 20)        # both agents summed
        self.assertEqual(r["cache_read_tokens"], 14)
        self.assertEqual(r["cache_write_tokens"], 0)   # measured zero, not NULL
        self.assertEqual(r["provider"], "kimi")
        self.assertEqual(r["title"], "swarm run")

    def test_v2_state_cwd_epoch_ms_and_wire_protocol_provider(self):
        # Kimi Code 2.x state.json (version 2): workDir -> cwd, createdAt /
        # updatedAt in epoch ms; llm.request.provider names the wire protocol
        # ("openai"), so the row keeps the boot-pinned "kimi"; the
        # session-scope compaction record is real spend and is summed.
        tmp = Path(tempfile.mkdtemp())
        repo = tmp / "r"
        (repo / ".sc-worktrees/dev1").mkdir(parents=True)
        sess = tmp / "sessions/wd_dev1_x/session_2"
        (sess / "agents/main").mkdir(parents=True)
        (sess / "state.json").write_text(json.dumps({
            "id": "session_2", "version": 2,
            "cwd": str(repo / ".sc-worktrees/dev1"),
            "createdAt": 1794517874258, "updatedAt": 1794518434320,
            "archived": False, "agents": {}, "custom": {}}))
        def rec(i, o, scope):
            return json.dumps({"type": "usage.record", "model": "kimi-code/k3.1-pro",
                               "usage": {"inputOther": i, "output": o,
                                         "inputCacheRead": 3, "inputCacheCreation": 0},
                               "usageScope": scope})
        (sess / "agents/main/wire.jsonl").write_text("\n".join([
            json.dumps({"type": "llm.request", "provider": "openai",
                        "model": "k3.1-pro", "modelAlias": "kimi-code/k3.1-pro"}),
            rec(10, 2, "turn"), rec(100, 4, "session")]))
        orig = p_kimi.DATA_DIR
        p_kimi.DATA_DIR = tmp / "sessions"
        try:
            rows = p_kimi.sweep(repo, lambda ref: None, lambda m: None)
        finally:
            p_kimi.DATA_DIR = orig
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["status"], "ok")
        self.assertEqual(r["model"], "kimi-code/k3.1-pro")
        self.assertEqual(r["input_tokens"], 110)
        self.assertEqual(r["output_tokens"], 6)
        self.assertEqual(r["provider"], "kimi")
        self.assertEqual(r["cwd"], str(repo / ".sc-worktrees/dev1"))
        self.assertEqual(r["started_at"], "2026-11-12T21:11:14Z")
        self.assertEqual(r["ended_at"], "2026-11-12T21:20:34Z")
        self.assertIsNone(r["title"])


class OpencodeParserTest(unittest.TestCase):
    def test_reasoning_folds_into_output(self):
        # opencode reports reasoning DISJOINT from output; the row contract is
        # codex-shaped (reasoning ⊆ output), so the parser folds it in
        tmp = Path(tempfile.mkdtemp())
        repo = tmp / "r"
        repo.mkdir()
        db = tmp / "opencode.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE session (id TEXT, directory TEXT, title TEXT, "
                    "model TEXT, time_created INTEGER, time_updated INTEGER, "
                    "tokens_input INTEGER NOT NULL DEFAULT 0, "
                    "tokens_output INTEGER NOT NULL DEFAULT 0, "
                    "tokens_reasoning INTEGER NOT NULL DEFAULT 0, "
                    "tokens_cache_read INTEGER NOT NULL DEFAULT 0, "
                    "tokens_cache_write INTEGER NOT NULL DEFAULT 0)")
        con.execute("INSERT INTO session VALUES ('ses_1', ?, 't', "
                    "'{\"id\": \"gpt-5.5\", \"providerID\": \"openai\"}', "
                    "1781566825695, 1781566825695, 100, 80, 20, 500, 0)",
                    (str(repo),))
        con.commit()
        con.close()
        orig = p_opencode.DB
        p_opencode.DB = db
        try:
            rows = p_opencode.sweep(repo, lambda ref: None, lambda m: None)
        finally:
            p_opencode.DB = orig
        self.assertEqual(len(rows), 1)
        r = rows[0]
        self.assertEqual(r["output_tokens"], 100)      # 80 output + 20 reasoning
        self.assertEqual(r["reasoning_tokens"], 20)    # split kept informationally
        self.assertEqual(r["input_tokens"], 100)
        self.assertEqual(r["provider"], "openai")


class AnalyticsUsageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "shell_db.db"
        build_engine_db(self.db)
        self.con = sqlite3.connect(self.db)
        self.con.row_factory = sqlite3.Row

    def tearDown(self):
        self.con.close()

    def add_usage(self, shell_id, harness, ref, model, provider, started_at):
        self.con.execute(
            "INSERT INTO session_token_usage "
            "(shell_id, harness, harness_session_ref, model, provider, started_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (shell_id, harness, ref, model, provider, started_at))

    def favorites(self, **query):
        q = {key: [value] for key, value in query.items()}
        return server.get_analytics_usage(self.con, q)["favorite_models"]

    def test_favorite_models_share_the_time_and_usage_filters(self):
        for i in range(4):
            self.add_usage(1, "codex", f"old-{i}", "gpt-old", "openai",
                           "2026-01-01T10:00:00Z")
        self.add_usage(1, "codex", "codex-recent", "gpt-recent", "openai",
                       "2026-07-19T10:00:00Z")
        for i in range(2):
            self.add_usage(1, "kimi", f"kimi-{i}", "kimi-code/k3", "moonshot",
                           "2026-07-19T10:00:00Z")
        for i in range(3):
            self.add_usage(2, "codex", f"dev-{i}", "gpt-dev", "openai",
                           "2026-07-19T10:00:00Z")
        self.add_usage(2, "claude", "claude-1", "claude-sonnet", "anthropic",
                       "2026-07-19T10:00:00Z")
        for i in range(5):
            self.add_usage(1, "codex", f"future-{i}", "gpt-future", "openai",
                           "2026-08-01T10:00:00Z")
        self.con.commit()

        window = {"from": "2026-07-01T00:00:00Z", "to": "2026-08-01T00:00:00Z"}
        cases = [
            ({}, [
                {"flavor": "admin", "model": "gpt-future", "sessions": 5},
                {"flavor": "dev", "model": "gpt-dev", "sessions": 3},
            ]),
            (window, [
                {"flavor": "admin", "model": "kimi-code/k3", "sessions": 2},
                {"flavor": "dev", "model": "gpt-dev", "sessions": 3},
            ]),
            ({**window, "harness": "codex"}, [
                {"flavor": "admin", "model": "gpt-recent", "sessions": 1},
                {"flavor": "dev", "model": "gpt-dev", "sessions": 3},
            ]),
            ({**window, "model": "kimi-code/k3"}, [
                {"flavor": "admin", "model": "kimi-code/k3", "sessions": 2},
            ]),
            ({**window, "model": "claude-sonnet"}, [
                {"flavor": "dev", "model": "claude-sonnet", "sessions": 1},
            ]),
            ({**window, "provider": "moonshot"}, [
                {"flavor": "admin", "model": "kimi-code/k3", "sessions": 2},
            ]),
            ({**window, "shell": "2"}, [
                {"flavor": "dev", "model": "gpt-dev", "sessions": 3},
            ]),
        ]
        for query, expected in cases:
            with self.subTest(query=query):
                self.assertEqual(expected, self.favorites(**query))


class CollectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "shell_db.db"
        build_engine_db(self.db)
        self._db, self._root = analytics.DB_PATH, analytics.REPO_ROOT
        analytics.DB_PATH = self.db
        analytics.REPO_ROOT = self.tmp / "repo"
        (analytics.REPO_ROOT / ".sc-worktrees/dev1").mkdir(parents=True)

    def tearDown(self):
        analytics.DB_PATH, analytics.REPO_ROOT = self._db, self._root

    def con(self):
        c = sqlite3.connect(self.db)
        c.row_factory = sqlite3.Row
        return c

    def test_upsert_null_model_idempotent(self):
        con = self.con()
        r = {"harness": "claude", "harness_session_ref": "/x.jsonl", "model": None,
             "provider": "anthropic", "title": None, "started_at": None,
             "ended_at": None, "input_tokens": None, "output_tokens": None,
             "cache_read_tokens": None, "cache_write_tokens": None,
             "reasoning_tokens": None, "status": "no_usage", "parser_version": "1"}
        self.assertEqual(analytics._upsert(con, r, "2026-07-19T10:00:00Z"), "insert")
        self.assertEqual(analytics._upsert(con, r, "2026-07-19T11:00:00Z"), "update")
        n, cap = con.execute("SELECT COUNT(*), MAX(captured_at) FROM session_token_usage").fetchone()
        self.assertEqual(n, 1)
        self.assertEqual(cap, "2026-07-19T11:00:00Z")

    def test_since_fn_version_pinned(self):
        # rows written by an OLDER parser version don't gate the skip — a
        # version bump must force the full re-parse
        con = self.con()
        r = {"harness": "claude", "harness_session_ref": "/x.jsonl", "model": "m",
             "provider": None, "title": None, "started_at": None, "ended_at": None,
             "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": None,
             "cache_write_tokens": None, "reasoning_tokens": None,
             "status": "ok", "parser_version": "1"}
        analytics._upsert(con, r, "2026-07-19T10:00:00Z")
        con.commit()
        self.assertIsNotNone(analytics._since_fn(con, "claude", "1")("/x.jsonl"))
        self.assertIsNone(analytics._since_fn(con, "claude", "2")("/x.jsonl"))
        self.assertIsNone(analytics._since_fn(con, "kimi", "1")("/x.jsonl"))

    def test_parse_cache_roundtrip_and_version_pin(self):
        # migration 0073: the payload persists per harness, pinned to the
        # parser version — a bump discards it (forcing the full re-parse)
        con = self.con()
        analytics._save_cache(con, "claude", "2", {"files": {"/a.jsonl": {"size": 1}}})
        self.assertEqual(analytics._load_cache(con, "claude", "2"),
                         {"files": {"/a.jsonl": {"size": 1}}})
        self.assertEqual(analytics._load_cache(con, "claude", "3"), {})  # version pin
        self.assertEqual(analytics._load_cache(con, "kimi", "1"), {})    # absent
        analytics._save_cache(con, "claude", "3", {"x": 1})              # upsert in place
        self.assertEqual(analytics._load_cache(con, "claude", "3"), {"x": 1})
        n = con.execute("SELECT COUNT(*) FROM analytics_parse_cache").fetchone()[0]
        self.assertEqual(n, 1)
        analytics._save_cache(con, "claude", "3", {})                    # empty: no write
        self.assertEqual(analytics._load_cache(con, "claude", "3"), {"x": 1})

    def test_attribution_windows(self):
        con = self.con()
        wt = str(analytics.REPO_ROOT / ".sc-worktrees/dev1")
        # dev1 booted twice with claude: window 1 [09:00, 11:00), window 2 [11:00, ∞)
        con.execute("INSERT INTO shell_memory_archives (archive_id, shell_id, session_id, "
                    "date, started_at, harness) VALUES (10, 2, '0001', '2026-07-19', "
                    "'2026-07-19T09:00:00Z', 'claude')")
        con.execute("INSERT INTO shell_memory_archives (archive_id, shell_id, session_id, "
                    "date, started_at, harness) VALUES (11, 2, '0002', '2026-07-19', "
                    "'2026-07-19T11:00:00Z', 'claude')")
        base = {"model": "m", "provider": None, "title": None, "ended_at": None,
                "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": None,
                "cache_write_tokens": None, "reasoning_tokens": None,
                "status": "ok", "parser_version": "1"}
        rows = [
            {**base, "harness": "claude", "harness_session_ref": "s1",
             "started_at": "2026-07-19T09:30:00Z", "cwd": wt},          # → archive 10
            {**base, "harness": "claude", "harness_session_ref": "s2",
             "started_at": "2026-07-19T12:00:00Z", "cwd": wt},          # → archive 11 (open)
            {**base, "harness": "kimi", "harness_session_ref": "s3",
             "started_at": "2026-07-19T09:30:00Z", "cwd": wt},          # harness mismatch → NULL
            {**base, "harness": "claude", "harness_session_ref": "s4",
             "started_at": "2026-07-19T09:30:00Z", "cwd": "/somewhere/else"},  # cwd off-repo → NULL
        ]
        for r in rows:
            analytics._upsert(con, r, "2026-07-19T13:00:00Z")
        con.commit()
        n, shell_only = analytics._attribute(con, rows, lambda m: None)
        con.commit()
        self.assertEqual(n, 2)
        self.assertEqual(shell_only, 1)  # s3: no kimi window, but cwd → dev1
        got = {r["harness_session_ref"]: (r["archive_id"], r["shell_id"]) for r in
               con.execute("SELECT harness_session_ref, archive_id, shell_id "
                           "FROM session_token_usage")}
        self.assertEqual(got["s1"], (10, 2))
        self.assertEqual(got["s2"], (11, 2))
        self.assertEqual(got["s3"], (None, 2))   # shell-only: flavor rollups see it
        self.assertEqual(got["s4"], (None, None))  # off-repo → nothing, not admin
        # ended_at backfill: archive 10's end = its attributed rows' max ended_at
        con.execute("UPDATE session_token_usage SET ended_at='2026-07-19T10:30:00Z' "
                    "WHERE harness_session_ref='s1'")
        analytics._backfill_ended(con)
        con.commit()
        self.assertEqual(con.execute("SELECT ended_at FROM shell_memory_archives "
                                     "WHERE archive_id=10").fetchone()[0],
                         "2026-07-19T10:30:00Z")

    def test_shell_only_attribution(self):
        """Rows predating lifecycle archives still get shell_id from cwd alone;
        a later window match upgrades them to full attribution; deleted Admin
        history does not make root-cwd attribution ambiguous."""
        con = self.con()
        wt = str(analytics.REPO_ROOT / ".sc-worktrees/dev1")
        root = str(analytics.REPO_ROOT)
        base = {"model": "m", "provider": None, "title": None, "ended_at": None,
                "input_tokens": 1, "output_tokens": 1, "cache_read_tokens": None,
                "cache_write_tokens": None, "reasoning_tokens": None,
                "status": "ok", "parser_version": "1"}
        rows = [
            {**base, "harness": "claude", "harness_session_ref": "h1",
             "started_at": "2026-06-01T09:00:00Z", "cwd": wt},    # worktree → dev1
            {**base, "harness": "claude", "harness_session_ref": "h2",
             "started_at": "2026-06-01T09:00:00Z", "cwd": root},  # root → sole admin
            {**base, "harness": "claude", "harness_session_ref": "h3",
             "started_at": None, "cwd": wt},                      # no timestamp: still ok
        ]
        for r in rows:
            analytics._upsert(con, r, "2026-07-19T13:00:00Z")
        con.commit()
        n, shell_only = analytics._attribute(con, rows, lambda m: None)
        con.commit()
        self.assertEqual((n, shell_only), (0, 3))
        got = {r["harness_session_ref"]: (r["archive_id"], r["shell_id"]) for r in
               con.execute("SELECT harness_session_ref, archive_id, shell_id "
                           "FROM session_token_usage")}
        self.assertEqual(got["h1"], (None, 2))
        self.assertEqual(got["h2"], (None, 1))
        self.assertEqual(got["h3"], (None, 2))
        # a lifecycle archive appearing later upgrades the shell-only row
        con.execute("INSERT INTO shell_memory_archives (archive_id, shell_id, "
                    "session_id, date, started_at, harness) VALUES (20, 2, '0001', "
                    "'2026-06-01', '2026-06-01T08:00:00Z', 'claude')")
        con.commit()
        n, shell_only = analytics._attribute(con, [rows[0]], lambda m: None)
        con.commit()
        self.assertEqual((n, shell_only), (1, 0))
        got = con.execute("SELECT archive_id, shell_id FROM session_token_usage "
                          "WHERE harness_session_ref='h1'").fetchone()
        self.assertEqual((got[0], got[1]), (20, 2))
        # A deleted historical Admin does not compete with the canonical active
        # Admin for root-cwd attribution.
        con.execute("INSERT INTO shells (shell_id, display_name, shortname, mandate, "
                    "system_prompt, user_id, is_shared, has_identity, bootstrapped, "
                    "flavor, api_key, is_deleted) VALUES (3, 'Admin2', 'adm2', 't', "
                    "'sp', 1, 0, 1, 0, 'admin', 'tok-b', 1)")
        con.commit()
        rows[1]["harness_session_ref"] = "h4"
        analytics._upsert(con, rows[1], "2026-07-19T13:00:00Z")
        con.commit()
        n, shell_only = analytics._attribute(con, [rows[1]], lambda m: None)
        con.commit()
        self.assertEqual((n, shell_only), (0, 1))
        self.assertEqual(con.execute(
            "SELECT shell_id FROM session_token_usage "
            "WHERE harness_session_ref='h4'").fetchone()[0], 1)

    def test_subagent_session_is_attributed_to_its_launching_shell_and_run(self):
        """Feature #96, spec #273 AC 16: a sweep over a session whose cwd is
        `.sc-worktrees/agent-<run_id>` gives the usage row the launching
        shell's id and the run id, and shows the tokens on the run row."""
        con = self.con()
        con.execute(
            "INSERT INTO runs (run_id, owner_shell_id, registration_key, kind, label, argv, "
            "cwd, evidence_path) VALUES (41, 2, 'k', 'agent', 'review', '[\"claude\"]', ?, '/e')",
            (str(analytics.REPO_ROOT / ".sc-worktrees/agent-41"),))
        con.execute(
            "INSERT INTO run_agents (run_id, harness, requested_model, worktree, base_commit) "
            "VALUES (41, 'claude', 'haiku', ?, ?)",
            (str(analytics.REPO_ROOT / ".sc-worktrees/agent-41"), "a" * 40))
        # A command job of the same number as a second worktree is not a subagent.
        con.execute(
            "INSERT INTO runs (run_id, owner_shell_id, registration_key, kind, label, argv, "
            "cwd, evidence_path) VALUES (42, 2, 'j', 'job', 'x', '[\"true\"]', '/r', '/e')")
        # The launching shell (dev1, a Codex session) was live at the time.
        con.execute("INSERT INTO shell_memory_archives (archive_id, shell_id, session_id, "
                    "date, started_at, harness) VALUES (30, 2, '0001', '2026-07-19', "
                    "'2026-07-19T09:00:00Z', 'codex')")
        con.commit()
        con.close()

        data = self.tmp / "claude-data"
        original = p_claude.DATA_DIR
        p_claude.DATA_DIR = data
        self.addCleanup(setattr, p_claude, "DATA_DIR", original)
        for run_id in (41, 42):
            cwd = str(analytics.REPO_ROOT / f".sc-worktrees/agent-{run_id}")
            project = data / p_claude._encode(cwd)
            project.mkdir(parents=True)
            (project / f"session-{run_id}.jsonl").write_text("\n".join([
                user_line("check the spec", cwd=cwd),
                usage_line(f"m{run_id}a", model="claude-haiku-5-5", cwd=cwd, inp=100),
                usage_line(f"m{run_id}b", model="claude-haiku-5-5", cwd=cwd, inp=40,
                           ts="2026-07-19T10:05:00Z"),
            ]) + "\n")

        summary = analytics.sweep(only="claude", quiet=True)
        self.assertEqual(summary["inserted"], 2)
        con = self.con()
        got = {r["harness_session_ref"].rsplit("/", 1)[-1]: dict(r) for r in con.execute(
            "SELECT * FROM session_token_usage")}
        tagged = next(v for k, v in got.items() if "session-41" in k)
        self.assertEqual((tagged["shell_id"], tagged["run_id"]), (2, 41))
        # Not unattributed: it sits in the launching shell's session, whatever
        # harness the subagent ran on.
        self.assertEqual(tagged["archive_id"], 30)
        other = next(v for k, v in got.items() if "session-42" in k)
        self.assertEqual((other["shell_id"], other["run_id"], other["archive_id"]),
                         (None, None, None))
        # The run row shows the tokens once a sweep has read them.
        usage = json.loads(con.execute(
            "SELECT usage_json FROM run_agents WHERE run_id=41").fetchone()[0])
        self.assertEqual(usage["input_tokens"], 140)
        self.assertEqual(usage["output_tokens"], 20)
        self.assertEqual(usage["cache_read_tokens"], 40)
        self.assertEqual(usage["models"], ["claude-haiku-5-5"])
        self.assertTrue(usage["swept_at"])
        import runs as runs_module
        row = runs_module.RunStore(con, self.tmp / "engine").get(41)
        self.assertEqual(row["agent"]["usage_json"]["input_tokens"], 140)
        # A second sweep is idempotent.
        analytics.sweep(only="claude", quiet=True, full=True)
        self.assertEqual(con.execute(
            "SELECT count(*) FROM session_token_usage").fetchone()[0], 2)
        self.assertEqual(json.loads(con.execute(
            "SELECT usage_json FROM run_agents WHERE run_id=41").fetchone()[0])["input_tokens"],
            140)


@pytest.fixture
def history_sources(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    repo.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    db = tmp_path / "engine.sqlite3"
    build_engine_db(db)
    monkeypatch.setattr(analytics, "DB_PATH", db)
    monkeypatch.setattr(analytics, "REPO_ROOT", repo)
    for parser in (p_claude, p_codex, p_kimi, p_vibe):
        monkeypatch.setattr(parser, "DATA_DIR", home / parser.HARNESS)
    monkeypatch.setattr(p_opencode, "DB", home / "opencode.sqlite3")
    now = datetime.now(UTC).replace(microsecond=0)
    end = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    sources = {}
    with closing(sqlite3.connect(p_opencode.DB)) as con, con:
        con.execute("CREATE TABLE session (id, directory, title, model, time_created, time_updated, "
                    "tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write)")
        for label, days in (("expired", 30), ("recent", 29)):
            created = now - timedelta(days=days)
            start = created.strftime("%Y-%m-%dT%H:%M:%SZ")
            claude = p_claude.DATA_DIR / p_claude._encode(str(repo)) / (label + ".jsonl")
            claude.parent.mkdir(parents=True, exist_ok=True)
            claude.write_text(user_line("claude-" + label, str(repo), start) + "\n"
                              + usage_line(label, cwd=str(repo), ts=end) + "\n")
            codex = p_codex.DATA_DIR / "2026/01/01" / ("rollout-" + label + ".jsonl")
            codex.parent.mkdir(parents=True, exist_ok=True)
            codex.write_text("\n".join(map(json.dumps, [
                {"type": "session_meta", "timestamp": start,
                 "payload": {"cwd": str(repo), "model_provider": "openai"}},
                {"type": "response_item", "timestamp": start,
                 "payload": {"type": "message", "role": "user", "content": "codex-" + label}},
                {"type": "turn_context", "payload": {"model": "gpt-test"}},
                {"type": "event_msg", "timestamp": end, "payload": {"type": "token_count", "info": {
                    "total_token_usage": {"input_tokens": 100, "output_tokens": 10}}}},
            ])))
            kimi = p_kimi.DATA_DIR / "wd_test" / ("session_" + label)
            wire = kimi / "agents/main/wire.jsonl"
            wire.parent.mkdir(parents=True)
            (kimi / "state.json").write_text(json.dumps({
                "cwd": str(repo), "createdAt": int(created.timestamp() * 1000),
                "updatedAt": int(now.timestamp() * 1000), "title": "kimi-" + label,
            }))
            wire.write_text(json.dumps({"type": "usage.record", "model": "kimi-test",
                                        "usage": {"inputOther": 100, "output": 10}}))
            vibe = p_vibe.DATA_DIR / label / "meta.json"
            vibe.parent.mkdir(parents=True)
            vibe.write_text(json.dumps({
                "environment": {"working_directory": str(repo)}, "title": "vibe-" + label,
                "start_time": start, "end_time": end, "config": {"active_model": "vibe-test"},
                "stats": {"session_prompt_tokens": 100, "session_completion_tokens": 10},
            }))
            con.execute("INSERT INTO session VALUES (?,?,?,?,?,?,?,?,?,?,?)", (
                label, str(repo), "opencode-" + label, '{"id":"oc-test","providerID":"test"}',
                int(created.timestamp() * 1000), int(now.timestamp() * 1000), 100, 10, 0, 0, 0))
            sources[label] = (claude, codex, kimi / "state.json", wire, vibe)
    for paths in sources.values():
        for path in paths:
            os.utime(path, (now.timestamp() - 10, now.timestamp() - 10))
    return db, repo, now, sources


def test_conversation_title_expiry_all_harnesses(history_sources, monkeypatch):
    db, repo, now, sources = history_sources
    clock = [now - timedelta(days=1)]
    monkeypatch.setattr(analytics.retention, "utc_now", lambda: clock[0])

    def usage():
        with closing(sqlite3.connect(db)) as con:
            con.row_factory = sqlite3.Row
            return [dict(r) for r in con.execute("SELECT * FROM session_token_usage ORDER BY usage_id")]

    analytics.sweep(quiet=True)
    original = usage()
    assert len(original) == 10
    assert {r["title"] for r in original} == {
        f"{h}-{label}" for h in analytics.token_parsers.HARNESSES for label in sources}
    with closing(sqlite3.connect(db)) as con, con:
        version, payload = con.execute("SELECT parser_version, payload FROM analytics_parse_cache").fetchone()
        assert version == p_claude.CACHE_VERSION
        assert "claude-expired" not in payload and "claude-recent" not in payload
        cache = json.loads(payload)
        old_entry = cache["files"][str(sources["expired"][0])]
        # Simulate the legacy cache shipped before retention.
        old_entry["state"]["title"] = "claude-expired"
        del old_entry["state"]["title_at"]
        con.execute("UPDATE analytics_parse_cache SET parser_version=?, payload=?",
                    (p_claude.TITLE_ONLY_PREVIOUS_VERSION, json.dumps(cache)))
        # The API's read guard works even before a scheduled write.
        con.row_factory = sqlite3.Row
        cutoff = (now - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
        old_cards = [c for c in server.get_analytics_sessions(con, {"days": ["183"]})["sessions"]
                     if c["started_at"] == cutoff]
        assert len(old_cards) == 5 and all(c["title"] is None for c in old_cards)

    clock[0] = now
    # Database-only maintenance also works when an instance is stopped. No
    # parser loading, native stat/walk, or usage re-aggregation is required.
    with closing(sqlite3.connect(db)) as idle, monkeypatch.context() as m:
        # A long-lived connection with no active read transaction should
        # not leave the old text in the WAL after successful maintenance.
        idle.execute("PRAGMA journal_mode=WAL")
        m.setattr(analytics, "_load_parsers", lambda *args: pytest.fail("native sweep"))
        assert analytics.expire_history(db, repo_root=repo) == 5
        assert analytics.expire_history(db, repo_root=repo) == 0
        wal = db.with_name(db.name + "-wal")
        assert not wal.exists() or wal.stat().st_size == 0
    with closing(sqlite3.connect(db)) as con:
        version, payload = con.execute("SELECT parser_version, payload FROM analytics_parse_cache").fetchone()
        assert version == p_claude.CACHE_VERSION
        assert "claude-expired" not in payload and "claude-recent" not in payload
        entry = json.loads(payload)["files"][str(sources["expired"][0])]
        assert entry["offset"] == old_entry["offset"]
        assert entry["state"]["per_model"] == old_entry["state"]["per_model"]
        assert entry["state"]["title_seen"]
    expected = [{**r, "title": None} if r["title"].endswith("-expired") else r for r in original]
    assert usage() == expected

    # A content-free cache needs no JSON decode during subsequent maintenance.
    with monkeypatch.context() as m:
        m.setattr(analytics.json, "loads", lambda *args: pytest.fail("cache decoded"))
        assert analytics.expire_history(db, repo_root=repo) == 0

    # Incremental and full sweeps cannot reimport old titles, even while the
    # native files still exist with current activity and recent mtimes.
    assert analytics.sweep(quiet=True)["updated"] == 0
    # Force Claude's dir aggregation with cached state: the recent title is
    # recovered from the ledger without re-reading its transcript.
    with monkeypatch.context() as m:
        m.setattr(analytics, "_since_fn", lambda *args: lambda ref: None)
        m.setattr(p_claude, "_parse_into", lambda *args: pytest.fail("cached transcript reread"))
        assert analytics.sweep(only="claude", quiet=True)["updated"] == 2
    analytics.sweep(quiet=True, full=True)
    for actual, prior in zip(usage(), expected):
        assert {k: v for k, v in actual.items() if k != "captured_at"} == {
            k: v for k, v in prior.items() if k != "captured_at"}

    # Native deletion is independent. A full sweep retains the ledger spend
    # for vanished sessions, including their now-null titles.
    for path in sources["expired"]:
        path.unlink()
    with closing(sqlite3.connect(p_opencode.DB)) as con, con:
        con.execute("DELETE FROM session WHERE id='expired'")
    analytics.sweep(quiet=True, full=True)
    assert len(usage()) == 10
    assert {r["title"] for r in usage()} == {None} | {
        f"{h}-recent" for h in analytics.token_parsers.HARNESSES}
    assert sum(r["input_tokens"] for r in usage()) == sum(r["input_tokens"] for r in original)
    assert all(f"{h}-expired".encode() not in db.read_bytes()
               for h in analytics.token_parsers.HARNESSES)


def test_title_bound_and_native_tail_reimport(history_sources, monkeypatch):
    db, _, now, sources = history_sources
    monkeypatch.setattr(analytics.retention, "utc_now", lambda: now)
    analytics.sweep(quiet=True)
    # A source retaining just a recent tail must not reset the old session's
    # lifetime, even on repeated full sweeps.
    vibe = sources["expired"][-1]
    meta = json.loads(vibe.read_text())
    meta["start_time"] = (now - timedelta(days=1)).isoformat()
    vibe.write_text(json.dumps(meta))
    for _ in range(2):
        analytics.sweep(only="vibe", quiet=True, full=True)
        with closing(sqlite3.connect(db)) as con:
            assert con.execute("SELECT title FROM session_token_usage WHERE harness='vibe' "
                               "AND harness_session_ref=?", (str(vibe),)).fetchone()[0] is None
    # A recent session header can contain a copied older prompt.
    codex = sources["recent"][1]
    records = [json.loads(line) for line in codex.read_text().splitlines()]
    records[1]["timestamp"] = (now - timedelta(days=31)).isoformat()
    codex.write_text("\n".join(map(json.dumps, records)))
    analytics.sweep(only="codex", quiet=True, full=True)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT title FROM session_token_usage WHERE harness='codex' "
                           "AND harness_session_ref=?", (str(codex),)).fetchone()[0] is None


def test_upgrade_revalidates_recent_prompt_titles_without_reparsing_old_spend(history_sources, monkeypatch):
    db, repo, now, sources = history_sources
    monkeypatch.setattr(analytics.retention, "utc_now", lambda: now - timedelta(days=1))
    analytics.sweep(quiet=True)
    with closing(sqlite3.connect(db)) as con, con:
        for parser in (p_claude, p_codex):
            con.execute("UPDATE session_token_usage SET parser_version=? WHERE harness=?",
                        (parser.TITLE_ONLY_PREVIOUS_VERSION, parser.HARNESS))
        payload = con.execute("SELECT payload FROM analytics_parse_cache").fetchone()[0]
        cache = json.loads(payload)
        for label in sources:
            state = cache["files"][str(sources[label][0])]["state"]
            state["title"] = "claude-" + label
            del state["title_at"]
        con.execute("UPDATE analytics_parse_cache SET parser_version=?, payload=?",
                    (p_claude.TITLE_ONLY_PREVIOUS_VERSION, json.dumps(cache)))
    monkeypatch.setattr(analytics.retention, "utc_now", lambda: now)
    # Startup/standalone maintenance removes unverified prompt titles even
    # if their session header is recent, pending validation from native data.
    assert analytics.expire_history(db, repo_root=repo) == 7
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT COUNT(title) FROM session_token_usage WHERE "
                           "harness IN ('claude','codex')").fetchone()[0] == 0
    parsed = []
    original_parse = p_claude._parse_into
    def track_parse(path, *args):
        parsed.append(path)
        return original_parse(path, *args)
    monkeypatch.setattr(p_claude, "_parse_into", track_parse)
    original_codex = p_codex._parse_file
    def track_codex(path, *args):
        parsed.append(path)
        return original_codex(path, *args)
    monkeypatch.setattr(p_codex, "_parse_file", track_codex)
    analytics.sweep(quiet=True)
    assert set(parsed) == set(sources["recent"][:2])
    with closing(sqlite3.connect(db)) as con:
        assert {r[0] for r in con.execute("SELECT title FROM session_token_usage WHERE title IS NOT NULL")} == {
            f"{h}-recent" for h in analytics.token_parsers.HARNESSES}
        assert con.execute("SELECT COUNT(*), SUM(input_tokens) FROM session_token_usage").fetchone() == (10, 1000)


def test_scoped_sweep_failure_and_api_startup_expire_all_harnesses(history_sources, monkeypatch):
    db, _, now, _ = history_sources
    clock = [now - timedelta(days=1)]
    monkeypatch.setattr(analytics.retention, "utc_now", lambda: clock[0])
    analytics.sweep(quiet=True)
    clock[0] = now

    def failed(*args, **kwargs):
        raise OSError("synthetic native store unavailable")

    monkeypatch.setattr(p_kimi, "sweep", failed)
    assert analytics.sweep(only="kimi", quiet=True)["notes"]
    with closing(sqlite3.connect(db)) as con, con:
        assert con.execute("SELECT COUNT(title) FROM session_token_usage").fetchone()[0] == 5
        # Simulate an old restored DB copy after the previous cleanup.
        con.execute("UPDATE session_token_usage SET title='startup-sentinel' WHERE title IS NULL")
    monkeypatch.setattr(server, "DB_PATH", db)
    monkeypatch.setattr(server, "_CSP", server._CSP)
    monkeypatch.setattr(server.ports_mod, "stored_engine_ops_port", lambda: None)
    monkeypatch.setattr(server, "require_current_schema", lambda path: None)
    # Stop at the next startup step, without launching runtime services.
    monkeypatch.setattr(server.backfill_shell_api_keys, "backfill", failed)
    with pytest.raises(OSError, match="synthetic native store unavailable"):
        server._run_server(0)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT COUNT(title) FROM session_token_usage").fetchone()[0] == 5
        assert con.execute("SELECT COUNT(*) FROM session_token_usage").fetchone()[0] == 10


@pytest.mark.parametrize("alias", [False, True], ids=["direct", "symlink"])
def test_engine_expiry_retries_wal_after_reader_releases(tmp_path, alias):
    real_db = tmp_path / "engine.sqlite3"
    build_engine_db(real_db)
    db = real_db
    if alias:
        db = tmp_path / "engine-alias.sqlite3"
        db.symlink_to(real_db.name)
    wal = real_db.with_name(real_db.name + "-wal")
    title = "old-vibe-engine-wal-sentinel"
    at = datetime.now(UTC)
    with closing(sqlite3.connect(db)) as keeper, closing(sqlite3.connect(db)) as reader:
        keeper.execute("PRAGMA journal_mode=WAL")
        keeper.execute("PRAGMA wal_autocheckpoint=0")
        keeper.execute(
            "INSERT INTO session_token_usage(harness,harness_session_ref,title,started_at,input_tokens) "
            "VALUES ('vibe','synthetic',?,?,17)", (title, (at - timedelta(days=31)).isoformat()))
        keeper.commit()
        reader.execute("BEGIN")
        assert reader.execute("SELECT title FROM session_token_usage").fetchone()[0] == title
        assert analytics.expire_history(db, repo_root=tmp_path, at=at) == 1
        assert keeper.execute("SELECT title,input_tokens FROM session_token_usage").fetchone() == (None, 17)
        assert reader.execute("SELECT title FROM session_token_usage").fetchone()[0] == title
        assert title.encode() in wal.read_bytes()
        reader.rollback()

        assert analytics.expire_history(db, repo_root=tmp_path, at=at) == 0
        assert wal.stat().st_size == 0
        assert title.encode() not in real_db.read_bytes()

        # Routine maintenance on an empty WAL does not invoke a checkpoint.
        commands = []
        keeper.set_trace_callback(commands.append)
        analytics.retention.checkpoint_content(keeper)
        assert not any("wal_checkpoint" in command for command in commands)


def _startup_until_backfill(db, monkeypatch):
    monkeypatch.setattr(server, "DB_PATH", db)
    monkeypatch.setattr(server, "_CSP", server._CSP)
    monkeypatch.setattr(server.ports_mod, "stored_engine_ops_port", lambda: None)
    with closing(sqlite3.connect(db)) as con, con:
        con.executemany("INSERT OR IGNORE INTO schema_migrations(filename) VALUES (?)",
                        [(migration.name,) for migration in MIGRATIONS.glob("*.sql")])

    def stop_after_cleanup(path):
        assert path == str(db)
        raise RuntimeError("synthetic stop before provisioning")

    monkeypatch.setattr(server.backfill_shell_api_keys, "backfill", stop_after_cleanup)
    with pytest.raises(RuntimeError, match="synthetic stop before provisioning"):
        server._run_server(0)


@pytest.mark.parametrize("corruption", ["cwd", "utf8", "token-map"])
def test_startup_discards_corrupt_legacy_cache_and_expires_titles(tmp_path, monkeypatch, corruption):
    db = tmp_path / "engine.sqlite3"
    build_engine_db(db)
    monkeypatch.setattr(analytics, "REPO_ROOT", tmp_path)
    path = tmp_path / "projects" / p_claude._encode(str(tmp_path)) / "synthetic.jsonl"
    old = (datetime.now(UTC) - timedelta(days=31)).isoformat()
    if corruption == "cwd":
        payload = json.dumps({"files": {str(path): {
            "state": {"title": "corrupt-cache-sentinel", "cwd": ["invalid"]}}}}).encode()
    elif corruption == "utf8":
        payload = b'{"title":"corrupt-cache-sentinel\xff"}'
    else:
        payload = json.dumps({"files": {str(path): {
            "size": 20, "offset": 20, "mtime": 1.0,
            "state": {"title": "corrupt-cache-sentinel", "cwd": str(tmp_path),
                      "ts_first": old, "ts_last": old, "bad": 0,
                      "per_model": {"synthetic": {"message": "invalid token map"}}}}}}).encode()
    with closing(sqlite3.connect(db)) as con, con:
        con.execute("INSERT INTO session_token_usage(harness,harness_session_ref,title,started_at,input_tokens) "
                    "VALUES ('vibe','synthetic','old-title-sentinel',?,23)", (old,))
        con.execute("INSERT INTO analytics_parse_cache(harness,parser_version,payload) "
                    "VALUES ('claude','2',CAST(? AS TEXT))", (payload,))

    _startup_until_backfill(db, monkeypatch)
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT title,input_tokens FROM session_token_usage").fetchone() == (None, 23)
        assert con.execute("SELECT COUNT(*) FROM analytics_parse_cache").fetchone()[0] == 0
    assert b"corrupt-cache-sentinel" not in db.read_bytes()
    assert b"old-title-sentinel" not in db.read_bytes()


def test_routine_expiry_does_not_read_unrelated_cache_payload(tmp_path):
    db = tmp_path / "engine.sqlite3"
    build_engine_db(db)
    with closing(sqlite3.connect(db)) as con, con:
        # A foreign cache is outside this collector's roster. Its invalid
        # UTF-8 would fail a SELECT that materializes every payload.
        con.execute("INSERT INTO analytics_parse_cache(harness,parser_version,payload) "
                    "VALUES ('unrelated','1',CAST(X'FF' AS TEXT))")
    assert analytics.expire_history(db, repo_root=tmp_path) == 0
    with closing(sqlite3.connect(db)) as con:
        assert con.execute("SELECT harness FROM analytics_parse_cache").fetchall() == [("unrelated",)]


@pytest.mark.parametrize("failure", [
    sqlite3.OperationalError("database is locked: private-sentinel"),
    RuntimeError("analytics failure: private-sentinel"),
])
def test_startup_defers_analytics_failure_without_logging_content(tmp_path, monkeypatch, caplog, failure):
    db = tmp_path / "engine.sqlite3"
    build_engine_db(db)

    def failed(database):
        assert database == db
        raise failure

    monkeypatch.setattr(analytics, "expire_history", failed)
    _startup_until_backfill(db, monkeypatch)
    assert "Analytics history expiry deferred" in caplog.text
    assert "private-sentinel" not in caplog.text


def test_title_clock_boundary():
    now = datetime(2026, 12, 20, 12, tzinfo=UTC)
    assert not analytics.retention.fresh("2026-11-20T13:00:00+01:00", now)
    assert analytics.retention.fresh("2026-11-20T13:00:01+01:00", now)
    assert not analytics.retention.fresh("2026-11-20T12:00:00Z", now)
    assert not analytics.retention.fresh(None, now)
    assert not analytics.retention.fresh("invalid", now)
    assert not analytics.retention.fresh("2026-12-20T12:00:01Z", now)


if __name__ == "__main__":
    unittest.main(verbosity=2)
