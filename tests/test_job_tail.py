"""Offline job tail with synthetic evidence and a stubbed API."""
from __future__ import annotations

import contextlib
import io
import sys
import tracemalloc
import urllib.error
from pathlib import Path
from unittest import mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"))
import job

BUDGET = 64 * 1024


@pytest.fixture
def log(tmp_path, monkeypatch):
    monkeypatch.setattr(job, "RUNS", tmp_path / "runs")
    monkeypatch.setattr(job, "JOBS", tmp_path / "jobs")
    monkeypatch.setattr(job, "SC_API_TOKEN", "")
    monkeypatch.setattr(job, "SC_API_BASE", "")
    path = job.RUNS / "1" / "log"
    path.parent.mkdir(parents=True)
    return path


@pytest.mark.parametrize(("data", "n", "expected"), [
    (b"first\nsecond\nthird\n", 2, "second\nthird\n"),
    (b"first\r\n\r\nlast", 2, "\nlast\n"),
    (b"first\rlast\r", 2, "first\nlast\n"),
    ("first\u2028café".encode(), 5, "first\ncafé\n"),
    (b"bad\xff\npartial\xe2\x82", 2, "bad\ufffd\npartial\ufffd\n"),
    (b"one\n\n", 1, "\n"),
    (b"", 50, ""),
    (b"one\ntwo\n", 0, "one\ntwo\n"),
])
def test_local_tail_lines(log, capsys, data, n, expected):
    log.write_bytes(data)
    assert job.main(["tail", "1", "-n", str(n)]) == 0
    captured = capsys.readouterr()
    assert captured.out == expected
    assert "local evidence (unauthoritative" in captured.err


@pytest.mark.parametrize("giant_line", [False, True])
def test_large_log_has_bounded_memory_and_output(log, giant_line):
    # Write 16 MiB incrementally so only the tail command is measured.
    block = b"x" * 1024 if giant_line else b"x" * 1023 + b"\n"
    with log.open("wb") as handle:
        for _ in range(16 * 1024):
            handle.write(block)
        handle.write(b"marker\n")
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        tracemalloc.start()
        try:
            assert job.main(["tail", "1", "-n", "1"]) == 0
            _, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    # Generous relative to the 64 KiB window, but far below the old full read.
    assert peak < 2 * 1024 * 1024, peak
    expected = "x" * (BUDGET - len(b"marker\n")) if giant_line else ""
    assert out.getvalue() == expected + "marker\n"


def test_byte_window_and_utf8_boundaries(log, capsys):
    # Cut the leading multibyte character and end on an unfinished write.
    suffix = b"\x82\xac" + b"x" * (BUDGET - 12) + b"\r\npartial\xe2"
    assert len(suffix) == BUDGET
    log.write_bytes(b"old\n\xe2" + suffix)
    assert job.main(["tail", "1", "-n", "99999"]) == 0
    assert capsys.readouterr().out == "\n".join(suffix.decode(errors="replace").splitlines()) + "\n"


def test_missing_log(log):
    with pytest.raises(SystemExit, match="no log for job '1'"):
        job.main(["tail", "1"])


def test_log_expires_before_open(log, monkeypatch):
    log.write_bytes(b"expired\n")
    original_open = Path.open

    def expire_then_open(path, *args, **kwargs):
        if path == log:
            log.unlink()
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", expire_then_open)
    with pytest.raises(SystemExit, match="no log for job '1'"):
        job.main(["tail", "1"])


def test_log_expires_after_open(log, monkeypatch, capsys):
    log.write_bytes(b"first\nmarker\n")
    original_open = Path.open

    def open_then_expire(path, *args, **kwargs):
        handle = original_open(path, *args, **kwargs)
        if path == log:
            log.unlink()
        return handle

    monkeypatch.setattr(Path, "open", open_then_expire)
    assert job.main(["tail", "1", "-n", "1"]) == 0
    assert capsys.readouterr().out == "marker\n"


@pytest.mark.parametrize("failure", [
    urllib.error.URLError("synthetic outage"),
    urllib.error.HTTPError("https://invalid.example", 404, "missing", {}, None),
])
def test_api_fallback(log, monkeypatch, capsys, failure):
    log.write_bytes(b"offline-marker\n")
    monkeypatch.setattr(job, "SC_API_TOKEN", "synthetic-token")
    monkeypatch.setattr(job, "SC_API_BASE", "https://invalid.example")
    with mock.patch.object(job, "_api", side_effect=failure) as api:
        assert job.main(["tail", "1"]) == 0
    api.assert_called_once_with("GET", "/_sc/runs/1/tail")
    captured = capsys.readouterr()
    assert captured.out == "offline-marker\n"
    assert "local evidence (unauthoritative" in captured.err


@pytest.mark.parametrize("status", [401, 403, 500])
def test_api_refusal_does_not_read_local(log, monkeypatch, status):
    monkeypatch.setattr(job, "SC_API_TOKEN", "synthetic-token")
    monkeypatch.setattr(job, "SC_API_BASE", "https://invalid.example")
    failure = urllib.error.HTTPError("https://invalid.example", status, "refused", {}, None)
    with (mock.patch.object(job, "_api", side_effect=failure),
          mock.patch.object(job, "job_dir") as local,
          pytest.raises(SystemExit, match=f"run access refused \\(HTTP {status}\\)")):
        job.main(["tail", "1"])
    local.assert_not_called()


def test_api_success_does_not_read_local(log, monkeypatch, capsys):
    monkeypatch.setattr(job, "SC_API_TOKEN", "synthetic-token")
    monkeypatch.setattr(job, "SC_API_BASE", "https://invalid.example")
    with (mock.patch.object(job, "_api", return_value={"text": "first\nlast\n"}) as api,
          mock.patch.object(job, "job_dir") as local):
        assert job.main(["tail", "1", "-n", "1"]) == 0
    api.assert_called_once_with("GET", "/_sc/runs/1/tail")
    local.assert_not_called()
    assert capsys.readouterr().out == "last\n"


def test_legacy_job_tail(log, monkeypatch, capsys):
    legacy = job.JOBS / "1-legacy" / "log"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy\nmarker\n")
    monkeypatch.setattr(job, "SC_API_TOKEN", "synthetic-token")
    monkeypatch.setattr(job, "SC_API_BASE", "https://invalid.example")
    with mock.patch.object(job, "_api") as api:
        assert job.main(["tail", "1-legacy", "-n", "1"]) == 0
    api.assert_not_called()
    assert capsys.readouterr().out == "marker\n"
