"""Private synthetic coverage of large analytics records and their fast path."""
from __future__ import annotations

import json
import os
import sys
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder/scripts"))
import analytics_retention as retention
from token_parsers import _records, claude, codex, kimi, vibe

NOW = datetime(2026, 12, 20, tzinfo=UTC)
RECENT = (NOW - timedelta(days=1)).isoformat()
OLD = (NOW - timedelta(days=31)).isoformat()


def write_lines(path, *records):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(record) + "\n" for record in records))


def sweep(parser, root, cache=None):
    return parser.sweep(root, lambda _: None, lambda _: None, cache=cache)


@pytest.mark.parametrize("size", [0, 16 * 1024**2])
def test_codex_large_records(tmp_path, monkeypatch, size):
    repo = tmp_path / "repo"
    monkeypatch.setattr(codex, "DATA_DIR", tmp_path)
    path = tmp_path / "2026/12/19/rollout-synthetic.jsonl"
    # Prompt begins after giant Unicode whitespace. Its capped title ends in
    # whitespace, which must survive if further text follows.
    title = "hello 😀" + " " * 600 + "tail"
    write_lines(path,
                {"type": "session_meta", "timestamp": RECENT,
                 "payload": {"instructions": "a" * size, "cwd": str(repo),
                             "model_provider": "openai"}},
                {"type": "response_item", "timestamp": RECENT,
                 "payload": {"content": [{"text": ""}, {"text": " " * size + title},
                                         {"text": "ignored"}],
                             "type": "message", "role": "user"}},
                {"type": "turn_context", "payload": {"model": "gpt"}},
                {"type": "event_msg", "payload": {"type": "token_count",
                    "info": {"total_token_usage": {"input_tokens": 70, "output_tokens": 8}}}},
                {"type": "event_msg", "timestamp": RECENT,
                 "payload": {"type": "token_count", "info": {
                     "transcript": {"a": ["x" * size, {"quoted": "\\\"\n"}]},
                     "total_token_usage": {"input_tokens": 100, "cached_input_tokens": 25,
                                           "output_tokens": 15, "reasoning_output_tokens": 5}}}},
                {"type": "response_item", "payload": {"type": "function_call_output",
                                                     "output": "z" * size}})
    tracemalloc.start()
    try:
        [row] = sweep(codex, repo)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024**2
    assert row["input_tokens"] == 75
    assert row["output_tokens"] == 15
    assert row["cache_read_tokens"] == 25
    assert row["reasoning_tokens"] == 5
    assert row["cwd"] == str(repo)
    assert row["title"] == title[:500]
    assert retention.retained_title(row, NOW) == title[:500]


def test_claude_large_records_and_partial_append(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    monkeypatch.setattr(claude, "DATA_DIR", tmp_path)
    project = tmp_path / claude._encode(str(repo))
    a, b = project / "a.jsonl", project / "b.jsonl"
    big = "x" * (16 * 1024**2)
    prompt = {"type": "user", "timestamp": OLD, "cwd": str(repo),
              "message": {"content": [{"type": "tool_result", "content": big},
                                      {"type": "text", "text": "  old prompt " + big}]}}
    usage = {"type": "assistant", "timestamp": RECENT, "cwd": str(repo),
             "message": {"content": [{"type": "tool_result", "content": big}],
                         "model": "model", "id": "m1",
                         "usage": {"input_tokens": 42, "output_tokens": 7,
                                   "cache_read_input_tokens": 3, "cache_creation_input_tokens": 2}}}
    write_lines(a, prompt, usage, usage)
    os.utime(a, (1, 1))
    write_lines(b, usage)
    # A complete usage object before an unfinished large transcript string
    # must neither count yet nor move the byte-offset high-water mark.
    offset = a.stat().st_size
    with a.open("ab") as fh:
        fh.write(b'{"type":"assistant","message":{"id":"m2","model":"model",'
                 b'"usage":{"input_tokens":10},"content":"')
        fh.write(big.encode())
    os.utime(a, (1, 1))
    cache = {}
    tracemalloc.start()
    try:
        rows = sweep(claude, repo, cache)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024**2
    by_ref = {r["harness_session_ref"]: r for r in rows}
    row = by_ref[str(a)]
    assert row["input_tokens"] == 42
    assert row["output_tokens"] == 7
    assert row["cache_read_tokens"] == 3
    assert row["cache_write_tokens"] == 2
    assert row["status"] == "ok"
    assert row["title"] == ("old prompt " + big)[:500]
    assert retention.retained_title(row, NOW) is None
    assert by_ref[str(b)]["status"] == "no_usage"
    assert cache["files"][str(a)]["offset"] == offset
    with a.open("ab") as fh:
        fh.write(b'"}}\n')
    os.utime(a, (1, 1))
    rows = sweep(claude, repo, cache)
    assert rows == sweep(claude, repo)
    assert rows[0]["input_tokens"] == 52
    assert cache["files"][str(a)]["offset"] == a.stat().st_size


@pytest.mark.parametrize("size", [0, 16 * 1024**2])
def test_kimi_and_vibe_metadata_and_usage(tmp_path, monkeypatch, size):
    repo = tmp_path / "repo"
    big = "y" * size
    monkeypatch.setattr(kimi, "DATA_DIR", tmp_path / "kimi")
    session = kimi.DATA_DIR / "wd_a/session_a"
    wire = session / "agents/main/wire.jsonl"
    rec = {"type": "usage.record", "model": "kimi", "data": big,
           "usage": {"inputOther": 11, "output": 5, "inputCacheRead": 2, "inputCacheCreation": 0}}
    write_lines(wire, rec, rec)
    (session / "state.json").write_text(json.dumps({
        "title": "native", "createdAt": int(datetime.fromisoformat(OLD).timestamp() * 1000),
        "updatedAt": RECENT, "cwd": str(repo), "history": big}, indent=2))
    monkeypatch.setattr(vibe, "DATA_DIR", tmp_path / "vibe")
    meta = vibe.DATA_DIR / "session/meta.json"
    meta.parent.mkdir(parents=True)
    meta.write_text(json.dumps({
        "title": "native", "start_time": OLD, "end_time": RECENT,
        "config": {"models": [{"name": "m", "alias": "a", "provider": "p",
                              "prompt": big}], "active_model": "a"},
        "environment": {"working_directory": str(repo)},
        "stats": {"session_prompt_tokens": 17, "session_completion_tokens": 6}}, indent=2))
    tracemalloc.start()
    try:
        [kr] = sweep(kimi, repo)
        [vr] = sweep(vibe, repo)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert peak < 2 * 1024**2
    assert (kr["input_tokens"], kr["output_tokens"], kr["cache_read_tokens"],
            kr["cache_write_tokens"]) == (22, 10, 4, 0)
    assert (vr["provider"], vr["model"], vr["input_tokens"], vr["output_tokens"]) == ("p", "a", 17, 6)
    for row in (kr, vr):
        assert row["cwd"] == str(repo)
        assert row["title"] == "native"
        assert retention.retained_title(row, NOW) is None


def test_malformed_large_line_drained_and_partial_tail_retried(tmp_path):
    path = tmp_path / "claude.jsonl"
    good = {"cwd": "/synthetic", "message": {"id": "m", "usage": {"input_tokens": 9}}}
    prefix = b'{"cwd":"/wrong","message":{"id":"bad","usage":{"input_tokens":99}}, "ignored":"'
    with path.open("wb") as fh:
        fh.write(prefix + b"x" * (2 * _records.FAST_LIMIT) + b'\\q"}\n')
        fh.write(json.dumps(good).encode() + b"\n")
        offset = fh.tell()
        fh.write(prefix + b"x" * (2 * _records.FAST_LIMIT))
    state = claude._blank_state()
    assert claude._parse_into(path, state, 0, lambda _: None) == offset
    assert state["bad"] == 1
    assert state["cwd"] == "/synthetic"
    assert state["per_model"] == {"unknown": {"m": [9, None, None, None]}}


@pytest.mark.parametrize("typed", [True, False])
def test_prompt_projection_matches_normal_at_escape_and_utf8_boundaries(tmp_path, monkeypatch, typed):
    # Force many tiny read boundaries, including inside escaped keys, surrogate
    # pairs, multibyte UTF-8, and content later rejected as a title.
    monkeypatch.setattr(_records, "FAST_LIMIT", 24)
    monkeypatch.setattr(_records, "CHUNK", 7)
    spec = {"content": _records.Prompt(500, typed_blocks=typed)}
    title_from = (lambda rec: claude._title_from({"message": rec})) if typed else codex._title_from
    path = tmp_path / "records.jsonl"
    examples = [
        {"content": " \u2003😀\\\"\t" + " " * 600 + "end"},
        {"content": [{"type": "text", "text": " "}, {"type": "text", "text": "later"}]},
        {"content": [{"type": "tool_result", "text": ""}, {"type": "text", "text": "😀 hi"}]},
        {"content": [{"type": "text", "text": "<wrapper>"}, {"type": "text", "text": "later"}]},
        {"content": [{"type": "text", "text": 1}, {"type": "text", "text": "later"}]},
    ]
    for ascii_only in (True, False):
        with path.open("w") as fh:
            for rec in examples:
                fh.write(json.dumps(rec, ensure_ascii=ascii_only) + "\n")
        with path.open("rb") as fh:
            projected = [title_from(rec) for rec, _, _ in _records.records(fh, spec)]
        assert projected == [title_from(rec) for rec in examples]


def test_large_discarded_containers_and_duplicate_fields(tmp_path):
    path = tmp_path / "wire.jsonl"
    # Many small array values, a giant key, escaped field names, duplicate
    # keys, and numeric forms all go through the streaming grammar.
    raw = (
        b'{"type":"irrelevant","ty\\u0070e":"usage.record","model":"k",'
        b'"usage":{"inputOther":1,"inputOther":23,"output":2e1},'
        b'"ignored":[' + b'{"tool":[true,false,null,-0.5e+4,"\\\"\\\\"]},' * 4000
        + b'{' + b'"' + b"x" * (2 * _records.FAST_LIMIT) + b'":0},'
        + b"[" * 700 + b"0" + b"]" * 700 + b"]}"
    )
    path.write_bytes(raw)  # a valid final JSONL record without newline
    with path.open("rb") as fh:
        [(rec, end, terminated)] = list(_records.records(fh, kimi._WIRE_FIELDS))
    assert rec["type"] == "usage.record"
    assert rec["model"] == "k"
    assert rec["usage"] == {"inputOther": 23, "output": 20.0}
    assert end == len(raw)
    assert not terminated


@pytest.mark.parametrize("bad", [
    b'"\\u00fg"', b'"unterminated', b'"\x01"', b"[1,]", b'{"a":1,}',
    b"01", b"1e+", b"-", b"[1 2]", b'{"a" 1}', b"truefalse",
])
def test_streaming_validation_matches_json_decoder(bad):
    raw = b'{"usage":{"inputOther":10},"ignored":' + bad + b"}"
    with pytest.raises(json.JSONDecodeError):
        json.loads(raw)
    assert _records._large((raw[i:i+7] for i in range(0, len(raw), 7)), kimi._WIRE_FIELDS) is None


def test_codex_title_provenance_after_large_scaffolding(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    monkeypatch.setattr(codex, "DATA_DIR", tmp_path)
    path = tmp_path / "2026/12/19/rollout-old-prompt.jsonl"
    write_lines(path,
                {"type": "response_item", "timestamp": OLD,
                 "payload": {"type": "message", "role": "user", "content": "<env>" + "x" * 100000}},
                {"type": "session_meta", "timestamp": RECENT,
                 "payload": {"cwd": str(repo)}},
                {"type": "response_item", "timestamp": RECENT,
                 "payload": {"type": "message", "role": "user", "content": "actual " + "x" * 100000}},
                {"type": "event_msg", "payload": {"type": "token_count",
                    "info": {"total_token_usage": {"input_tokens": 10}}}})
    [row] = sweep(codex, repo)
    assert row["started_at"] == "2026-11-19T00:00:00Z"
    assert row["title_at"] == "2026-12-19T00:00:00Z"
    assert row["title"].startswith("actual ")
    assert row["input_tokens"] == 10
    assert retention.retained_title(row, NOW) is None


def test_full_rescan_ignores_partial_large_usage_until_append(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    monkeypatch.setattr(codex, "DATA_DIR", tmp_path / "codex")
    rollout = codex.DATA_DIR / "2026/12/19/rollout-partial.jsonl"
    write_lines(rollout,
                {"type": "session_meta", "payload": {"cwd": str(repo)}},
                {"type": "event_msg", "payload": {"type": "token_count",
                    "info": {"total_token_usage": {"input_tokens": 10}}}})
    monkeypatch.setattr(kimi, "DATA_DIR", tmp_path / "kimi")
    session = kimi.DATA_DIR / "wd_a/session_a"
    wire = session / "agents/main/wire.jsonl"
    write_lines(wire, {"type": "usage.record", "usage": {"inputOther": 10}})
    (session / "state.json").write_text(json.dumps({"cwd": str(repo)}))
    with rollout.open("ab") as fh:
        fh.write(b'{"type":"event_msg","payload":{"type":"token_count","info":'
                 b'{"total_token_usage":{"input_tokens":30}},"ignored":"')
        fh.write(b"x" * (2 * _records.FAST_LIMIT))
    with wire.open("ab") as fh:
        fh.write(b'{"type":"usage.record","usage":{"inputOther":20},"ignored":"')
        fh.write(b"x" * (2 * _records.FAST_LIMIT))
    assert sweep(codex, repo)[0]["input_tokens"] == 10
    assert sweep(kimi, repo)[0]["input_tokens"] == 10
    with rollout.open("ab") as fh:
        fh.write(b'"}}\n')
    with wire.open("ab") as fh:
        fh.write(b'"}\n')
    assert sweep(codex, repo)[0]["input_tokens"] == 30
    assert sweep(kimi, repo)[0]["input_tokens"] == 30
