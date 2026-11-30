"""Disposable fixture for reproducing lock and WAL failures on shared storage."""
from __future__ import annotations

import csv
import fcntl
import io
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import instance_state
from sandbox_devkit import DEFAULT_PARENT_IMAGE


class StateMountError(RuntimeError):
    """The selected context could not prove safe shared state."""


CONTAINER_PROBE = """
import errno
import fcntl
import sqlite3
import sys

held = sys.argv[1] == "held"
for name, lock in (("flock", fcntl.flock), ("lockf", fcntl.lockf)):
    with open(name, "r+b") as handle:
        try:
            lock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if not held or exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
        else:
            if held:
                sys.exit(f"{name} was acquired while macOS held it")

db = sqlite3.connect("probe.db", timeout=0.2)
if db.execute("PRAGMA journal_mode").fetchone() != ("wal",):
    sys.exit("SQLite WAL mode was not visible")
expected = [(1,)] if held else [(1,), (2,)]
if db.execute("SELECT value FROM probe ORDER BY value").fetchall() != expected:
    sys.exit("SQLite WAL rows were not visible")
try:
    db.execute("BEGIN IMMEDIATE")
except sqlite3.OperationalError as exc:
    if not held or exc.sqlite_errorcode != sqlite3.SQLITE_BUSY:
        raise
else:
    if held:
        sys.exit("SQLite WAL admitted a writer while macOS held the transaction")
    db.execute("INSERT INTO probe VALUES (3)")
    db.commit()
db.close()
"""


def _run_probe(scratch: Path, identity: str, phase: str) -> None:
    # Docker parses --mount as CSV. Unlike -v, a missing daemon-side bind
    # source must fail rather than create a directory on the daemon's machine.
    mount = io.StringIO()
    csv.writer(mount, lineterminator="\n").writerow(
        ("type=bind", f"source={scratch}", "target=/probe")
    )
    name = f"{scratch.name.lstrip('.')}-{phase}"
    try:
        result = subprocess.run(
            ["docker", "run", "--rm", "--name", name, "--network", "none",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--user", identity, "--mount", mount.getvalue().removesuffix("\n"),
             "--workdir", "/probe", DEFAULT_PARENT_IMAGE,
             "python3", "-c", CONTAINER_PROBE, phase],
            capture_output=True, text=True, timeout=120, check=False,
        )
    except (subprocess.TimeoutExpired, KeyboardInterrupt):
        # A stopped client can leave its daemon-side container running.
        try:
            subprocess.run(
                ["docker", "rm", "-f", name], capture_output=True, timeout=10, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            pass
        raise
    if result.returncode:
        detail = (result.stderr or result.stdout).strip()
        raise StateMountError(detail[-1200:] if detail else f"Docker exited {result.returncode}")


def check_state_mount(instance_config: Path, *, rootless: bool) -> None:
    collection = instance_state._state_home(os.environ) / instance_state.STATE_VENDOR / instance_state.STATE_COLLECTION
    config = instance_state._read_instance_config(instance_config, os.geteuid())
    instance_id = instance_state._persisted_instance_id(config)
    target = collection / instance_id if instance_id else collection
    # A fresh install has no instance identity or state directory yet. Probe
    # the filesystem that will hold it without creating that namespace.
    parent = next(path for path in (target, *target.parents) if path.is_dir())
    identity = "0:0" if rootless else f"{os.getuid()}:{os.getgid()}"
    try:
        with TemporaryDirectory(prefix=".sc-state-probe-", dir=parent) as temporary:
            scratch = Path(temporary)
            database = scratch / "probe.db"
            with (
                (scratch / "flock").open("w+b") as flock_handle,
                (scratch / "lockf").open("w+b") as lockf_handle,
                closing(sqlite3.connect(database)) as host,
            ):
                fcntl.flock(flock_handle, fcntl.LOCK_EX)
                fcntl.lockf(lockf_handle, fcntl.LOCK_EX)
                if host.execute("PRAGMA journal_mode=WAL").fetchone() != ("wal",):
                    raise StateMountError("macOS could not enable SQLite WAL on the mount")
                host.execute("CREATE TABLE probe (value INTEGER)")
                host.execute("INSERT INTO probe VALUES (1)")
                host.commit()
                host.execute("BEGIN IMMEDIATE")
                host.execute("INSERT INTO probe VALUES (2)")
                _run_probe(scratch, identity, "held")
                host.commit()
            _run_probe(scratch, identity, "released")
            with closing(sqlite3.connect(database)) as reopened:
                integrity = reopened.execute("PRAGMA integrity_check").fetchone()
                rows = reopened.execute("SELECT value FROM probe ORDER BY value").fetchall()
                if integrity != ("ok",) or rows != [(1,), (2,), (3,)]:
                    raise StateMountError("SQLite WAL did not preserve the committed rows")
    except (StateMountError, OSError, sqlite3.Error, subprocess.TimeoutExpired) as exc:
        detail = "Docker state probe timed out" if isinstance(exc, subprocess.TimeoutExpired) else str(exc)
        raise StateMountError(
            f"Mac Docker state mount {parent} failed for {target}: {detail}. "
            "Select a local Docker context with shared locks and SQLite WAL support, "
            "then retry, or use ./sc install --runtime host."
        ) from exc
