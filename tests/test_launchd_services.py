"""Ownership and recovery paths for the macOS service supervisor."""
from __future__ import annotations

import socket
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import broker_socket
import launchd_services as launchd


@pytest.fixture
def job(tmp_path, monkeypatch):
    root = tmp_path / "checkout with a space"
    monkeypatch.setattr(launchd, "ROOT", root)
    monkeypatch.setattr(launchd, "ENGINE", root / ".super-coder")
    monkeypatch.setattr(
        launchd, "persistent_path", lambda kind: tmp_path / f"{kind}.plist"
    )
    return launchd.Job("review")


def test_review_plist_carries_scratch_overrides(job, tmp_path, monkeypatch):
    value = str(tmp_path / "scratch with spaces")
    for key in ("TMPDIR", "TMP", "TEMP", "SC_MANAGED_SCRATCH", "PYTEST_DEBUG_TEMPROOT"):
        monkeypatch.setenv(key, value)
    env = job.plist(sys.executable, 8888, persist=False)["EnvironmentVariables"]
    assert all(env[key] == value for key in ("TMPDIR", "TMP", "TEMP", "SC_MANAGED_SCRATCH",
                                             "PYTEST_DEBUG_TEMPROOT"))


def test_no_login_does_not_create_runtime_files(job, monkeypatch):
    monkeypatch.setattr(
        launchd, "command", lambda *argv: subprocess.CompletedProcess(argv, 113)
    )
    with pytest.raises(launchd.ServiceError, match="Sign into the macOS desktop"):
        job.start(sys.executable)
    assert not job.run.exists()


def test_foreign_label_is_refused_without_bootout(job, monkeypatch):
    foreign = job.run / "another job.plist"
    check = Mock(return_value=subprocess.CompletedProcess(
        [], 0, stdout=f"\tpath = {foreign}\n\tpid = 999\n", stderr=""
    ))
    monkeypatch.setattr(launchd, "command", check)
    with pytest.raises(launchd.ServiceError, match="occupied by another job"):
        job.loaded()
    check.assert_called_once_with(launchd.LAUNCHCTL, "print", job.target)


def test_foreign_listener_is_refused_without_bootstrap(job, monkeypatch):
    monkeypatch.setattr(job, "loaded", lambda: None)
    monkeypatch.setattr(job, "endpoint", lambda: (8888, "/api/health"))
    monkeypatch.setattr(launchd, "listener", lambda _: True)
    bootstrap = Mock()
    monkeypatch.setattr(job, "bootstrap", bootstrap)

    with pytest.raises(launchd.ServiceError, match="127.0.0.1:8888 is already occupied"):
        job._start(sys.executable, persist=False, restart=False)
    bootstrap.assert_not_called()
    assert not job.transient.exists()


def test_failed_bootstrap_restores_previous_job_definition(job, monkeypatch):
    previous = job.plist(sys.executable, 8888, persist=True)
    launchd.write_plist(job.persistent, previous)
    monkeypatch.setattr(job, "loaded", Mock(side_effect=[(job.persistent, 999), None]))
    monkeypatch.setattr(job, "endpoint", lambda: (8889, "/api/health"))
    monkeypatch.setattr(launchd, "listener", lambda _: False)
    monkeypatch.setattr(job, "bootout", Mock())
    bootstrap = Mock(side_effect=[launchd.ServiceError("bootstrap failed"), None])
    monkeypatch.setattr(job, "bootstrap", bootstrap)

    with pytest.raises(launchd.ServiceError, match="bootstrap failed"):
        job._start(sys.executable, persist=True, restart=False)

    assert job.definition(job.persistent) == previous
    assert [call.args for call in bootstrap.call_args_list] == [
        (job.persistent,), (job.persistent,)
    ]


def test_socket_guard_preserves_live_listener_and_regular_file(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    path = Path("broker.sock")
    path.write_text("other owner")
    with pytest.raises(OSError, match="unowned broker socket"):
        broker_socket.remove_stale_socket(path)
    assert path.read_text() == "other owner"
    path.unlink()

    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        with pytest.raises(OSError, match="already serving"):
            broker_socket.remove_stale_socket(path)
        assert path.exists()
    broker_socket.remove_stale_socket(path)
    assert not path.exists()


def _printed(job, **fields):
    lines = [f"\tpath = {job.transient}"] + [
        f"\t{name.replace('_', ' ')} = {value}" for name, value in fields.items()
    ]
    return subprocess.CompletedProcess([], 0, stdout="\n".join(lines) + "\n", stderr="")


@pytest.fixture
def started(job, monkeypatch):
    """A job whose definition is on disk and whose clock the test drives."""
    launchd.write_plist(job.transient, job.plist(sys.executable, 8888, persist=False))
    clock = [0.0]
    monkeypatch.setattr(launchd.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        launchd.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    job.clock = clock
    return job


def test_a_start_slower_than_ten_seconds_is_still_ready(started, monkeypatch):
    job = started

    def command(*argv):
        if job.clock[0] < 12:
            return _printed(job, state="spawn scheduled", runs=0)
        return _printed(job, state="running", runs=1, pid=4242,
                        last_exit_code="(never exited)")

    monkeypatch.setattr(launchd, "command", command)
    monkeypatch.setattr(launchd, "owns_listener", lambda address, pid: job.clock[0] >= 14)
    monkeypatch.setattr(job, "answers", lambda address, route: job.clock[0] >= 15)

    assert job.await_ready(8888, "/health") == 4242
    assert 15 <= job.clock[0] < launchd.READY_SECONDS


def test_an_exited_process_ends_the_wait_and_names_an_empty_log(started, monkeypatch):
    job = started
    job.log.write_text("")
    monkeypatch.setattr(launchd, "command", lambda *argv: _printed(
        job, state="not running", runs=1, last_exit_code=78))
    monkeypatch.setattr(launchd, "owns_listener", Mock(return_value=False))

    with pytest.raises(launchd.ServiceError) as raised:
        job.await_ready(8888, "/health")
    message = str(raised.value)
    assert "its process exited before answering on 127.0.0.1:8888" in message
    assert "last exit code 78" in message
    assert f"its log {job.log} is empty" in message
    assert job.clock[0] == 0


def test_a_process_seen_and_then_gone_ends_the_wait(started, monkeypatch):
    job = started
    replies = iter([
        _printed(job, state="running", runs=1, pid=4242),
        _printed(job, state="not running", runs=1),
    ])
    monkeypatch.setattr(launchd, "command", lambda *argv: next(replies))
    monkeypatch.setattr(launchd, "owns_listener", Mock(return_value=False))

    with pytest.raises(launchd.ServiceError, match="its process exited before answering"):
        job.await_ready(8888, "/health")
    assert job.clock[0] == launchd.READY_POLL_SECONDS


@pytest.mark.parametrize("fields, listening, log, expected", [
    ({"state": "spawn scheduled", "runs": 0}, False, None,
     ("launchd has not started its process (launchd: state spawn scheduled)",
      "it wrote no log at")),
    ({"state": "running", "runs": 1, "pid": 4242}, False, "",
     ("pid 4242 is running but is not listening on 127.0.0.1:8888", "is empty")),
    ({"state": "running", "runs": 1, "pid": 4242}, True, "Traceback\n",
     ("pid 4242 is listening on 127.0.0.1:8888 but did not answer /health", "; see ")),
])
def test_a_timeout_says_how_far_the_start_got(
        started, monkeypatch, fields, listening, log, expected):
    job = started
    if log is not None:
        job.log.write_text(log)
    monkeypatch.setattr(launchd, "command", lambda *argv: _printed(job, **fields))
    monkeypatch.setattr(launchd, "owns_listener", lambda address, pid: listening)
    monkeypatch.setattr(job, "answers", lambda address, route: False)

    with pytest.raises(launchd.ServiceError) as raised:
        job.await_ready(8888, "/health")
    message = str(raised.value)
    assert f"did not become ready in {launchd.READY_SECONDS:g}s" in message
    for part in expected:
        assert part in message
    assert job.clock[0] >= launchd.READY_SECONDS


def test_a_start_that_is_not_ready_boots_the_job_out_and_removes_its_definition(
        job, monkeypatch):
    monkeypatch.setattr(job, "endpoint", lambda: (8888, "/api/health"))
    monkeypatch.setattr(launchd, "listener", lambda _: False)
    monkeypatch.setattr(job, "loaded", Mock(side_effect=[None, (job.transient, None)]))
    monkeypatch.setattr(job, "bootstrap", Mock())
    bootout = Mock()
    monkeypatch.setattr(job, "bootout", bootout)
    monkeypatch.setattr(job, "await_ready", Mock(
        side_effect=launchd.ServiceError("review did not become ready")))

    with pytest.raises(launchd.ServiceError, match="did not become ready"):
        job._start(sys.executable, persist=False, restart=False)
    bootout.assert_called_once_with()
    assert not job.transient.exists()
