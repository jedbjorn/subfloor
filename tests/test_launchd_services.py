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
