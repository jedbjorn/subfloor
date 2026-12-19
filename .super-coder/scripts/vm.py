#!/usr/bin/env python3
"""Windows Test VM — config read/write + live connection checks.

Link-only by design for `init`: the engine never creates the VM. The operator
brings a booted, licensed Windows guest; `vm adopt` (or a hand-written `vm
init`) links it, and `.subfloor/winbox.json` declares what the guest needs.
These checks validate that the `vm` block actually reaches a reachable,
provisioned box BEFORE it is saved to instance.json.

The config lives under the `vm` key of `.super-coder/instance.json` (so there is
no schema migration — the VM is a host resource, not shell state). It holds a
key PATH, never key material — secrets posture matches the rest of the engine.

Each check runs ONE real host-side command and returns {ok, output}, mirroring
api/server.py's run_script contract so the GUI can render it the same way.

    domain    virsh dominfo <domain>                 VM exists / visible to libvirt
    ssh       ssh ... echo ok                        auth + remote exec work
    snapshot  virsh snapshot-info <domain> <snap>    the named clean snapshot exists
    toolchain ssh ... <winbox.json checks>           the declared toolchain is present

The `toolchain` check is verify-only — it runs the fork's declared `checks` and
installs nothing. Provisioning is `./sc vm adopt`; a shell may also install
through `exec` and redefine the baseline with `bake`.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import fcntl
import http.client
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import ports
import project_root
import ts
import winbox

CHECKS = ("domain", "ssh", "snapshot", "toolchain")

# The broker listens here — a unix socket inside the bind-mounted engine dir, so
# the same absolute path resolves on the host (where the broker runs) and in the
# sandbox (where windows_devkit curls it). No network surface; fs-perm gated.
RUN_DIR = ports.ENGINE / "run"
SOCKET = RUN_DIR / "vm-broker.sock"

# The GUI seam (#263): a broker-owned `ssh -N -L` forwards this unix socket to
# the guest's localhost-bound GUI server port (dos-win-mcp). Same posture as the broker
# socket — lives in the bind mount, fs-perm gated (0600), no network surface.
MCP_SOCKET = RUN_DIR / "vm-mcp.sock"
MCP_PIDFILE = RUN_DIR / "vm-mcp-tunnel.pid"
MCP_LOCKFILE = RUN_DIR / "vm-mcp-tunnel.lock"
MCP_LOG = RUN_DIR / "vm-mcp-tunnel.log"
MCP_ENDPOINT_PATH = "/mcp"
MCP_PROTOCOL_VERSION = "2025-06-18"
MCP_PROBE_LIMIT = 8192
MCP_ENDPOINT_PROBE_TIMEOUT = 2.0
MCP_ENDPOINT_WAIT_TIMEOUT = 15.0
MCP_ENDPOINT_WAIT_INTERVAL = 0.5

PROCESS_STATE_VERSION = 1
PROCESS_STOP_TIMEOUT = 2.0
PROCESS_KILL_TIMEOUT = 1.0
PROCESS_POLL_INTERVAL = 0.05
PROCESS_VERIFY_TIMEOUT = 0.2
PROCESS_VERIFY_INTERVAL = 0.01


def _process_snapshot(pid: int) -> dict | None:
    """Return the current Linux process identity needed before signaling.

    PID values alone are unsafe across container restarts because a new PID
    namespace can recycle the number recorded on the shared bind mount.
    Field-22 start ticks make that identity stable; executable and command-line
    checks keep a valid-but-unrelated process from satisfying the record.
    """
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
        fields_after_comm = stat.rsplit(")", 1)[1].split()
        start_ticks = int(fields_after_comm[19])
        executable = os.path.realpath(os.readlink(f"/proc/{pid}/exe"))
        cmdline = [
            os.fsdecode(part)
            for part in Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
            if part
        ]
    except (IndexError, OSError, ValueError):
        return None
    if pid <= 0 or start_ticks < 0 or not executable or not cmdline:
        return None
    return {
        "pid": pid,
        "start_ticks": start_ticks,
        "executable": executable,
        "cmdline": cmdline,
    }


def _process_socket_inodes(pid: int) -> set[str]:
    """Return kernel socket inodes currently held by a Linux process."""
    inodes = set()
    try:
        descriptors = Path(f"/proc/{pid}/fd").iterdir()
        for descriptor in descriptors:
            try:
                target = os.readlink(descriptor)
            except OSError:
                continue
            if target.startswith("socket:[") and target.endswith("]"):
                inodes.add(target[8:-1])
    except (OSError, RuntimeError, ValueError):
        return set()
    return inodes


def _process_owns_tcp_listener(pid: int, port: int) -> bool:
    """Whether pid owns the loopback TCP listener for port."""
    inodes = _process_socket_inodes(pid)
    if not inodes:
        return False
    local = f"0100007F:{port:04X}"
    try:
        rows = Path("/proc/net/tcp").read_text().splitlines()[1:]
    except OSError:
        return False
    return any(
        len(fields) > 9
        and fields[1] == local
        and fields[3] == "0A"
        and fields[9] in inodes
        for fields in (row.split() for row in rows)
    )


def _process_owns_unix_listener(pid: int, path: Path) -> bool:
    """Whether pid owns the listening Unix socket at path."""
    inodes = _process_socket_inodes(pid)
    if not inodes:
        return False
    try:
        rows = Path("/proc/net/unix").read_text().splitlines()[1:]
    except OSError:
        return False
    expected_path = str(path)
    for row in rows:
        fields = row.split(maxsplit=7)
        if (
            len(fields) == 8
            and fields[3] == "00010000"
            and fields[4] == "0001"
            and fields[6] in inodes
            and fields[7] == expected_path
        ):
            return True
    return False


def _new_process_state(
    pid: int,
    *,
    kind: str,
    expected_executable: str,
    required_token: str,
    **details,
) -> dict | None:
    deadline = time.monotonic() + PROCESS_VERIFY_TIMEOUT
    snapshot = None
    while time.monotonic() < deadline:
        snapshot = _process_snapshot(pid)
        if _snapshot_matches(
            snapshot,
            expected_executable=expected_executable,
            required_token=required_token,
        ):
            break
        time.sleep(PROCESS_VERIFY_INTERVAL)
    else:
        return None
    return {
        "schema_version": PROCESS_STATE_VERSION,
        "kind": kind,
        "pid": snapshot["pid"],
        "start_ticks": snapshot["start_ticks"],
        "executable": snapshot["executable"],
        **details,
    }


def _snapshot_matches(
    snapshot: dict | None,
    *,
    expected_executable: str,
    required_token: str,
) -> bool:
    if snapshot is None:
        return False
    expected = os.path.realpath(expected_executable)
    return (
        snapshot["executable"] == expected
        and any(required_token in arg for arg in snapshot["cmdline"])
    )


def _read_process_state(path: Path) -> dict | None:
    try:
        state = json.loads(path.read_text())
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(state, dict):
        return None
    return state


def _owned_process(
    path: Path,
    *,
    kind: str,
    expected_executable: str,
    required_token: str,
) -> dict | None:
    state = _read_process_state(path)
    if (
        state is None
        or state.get("schema_version") != PROCESS_STATE_VERSION
        or state.get("kind") != kind
        or not isinstance(state.get("pid"), int)
        or not isinstance(state.get("start_ticks"), int)
        or not isinstance(state.get("executable"), str)
    ):
        return None
    snapshot = _process_snapshot(state["pid"])
    if not _snapshot_matches(
        snapshot,
        expected_executable=expected_executable,
        required_token=required_token,
    ):
        return None
    if (
        snapshot["start_ticks"] != state["start_ticks"]
        or snapshot["executable"] != state["executable"]
    ):
        return None
    return state


def _atomic_write_process_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    tmp = Path(raw_tmp)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(state, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


@contextmanager
def _process_state_lock(path: Path):
    """Serialize status-changing commands across host/container processes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    with os.fdopen(fd, "r+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def _process_record_matches(
    state: dict,
    *,
    expected_executable: str,
    required_token: str,
) -> bool:
    snapshot = _process_snapshot(state["pid"])
    return bool(
        _snapshot_matches(
            snapshot,
            expected_executable=expected_executable,
            required_token=required_token,
        )
        and snapshot["start_ticks"] == state["start_ticks"]
        and snapshot["executable"] == state["executable"]
    )


def _terminate_owned_process(
    state: dict,
    *,
    expected_executable: str,
    required_token: str,
) -> bool:
    """Stop only the exact recorded process, with a bounded TERM/KILL ladder."""
    if not _process_record_matches(
        state,
        expected_executable=expected_executable,
        required_token=required_token,
    ):
        return True
    try:
        os.kill(state["pid"], signal.SIGTERM)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    deadline = time.monotonic() + PROCESS_STOP_TIMEOUT
    while time.monotonic() < deadline:
        if not _process_record_matches(
            state,
            expected_executable=expected_executable,
            required_token=required_token,
        ):
            return True
        time.sleep(PROCESS_POLL_INTERVAL)
    if not _process_record_matches(
        state,
        expected_executable=expected_executable,
        required_token=required_token,
    ):
        return True
    try:
        os.kill(state["pid"], signal.SIGKILL)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    deadline = time.monotonic() + PROCESS_KILL_TIMEOUT
    while time.monotonic() < deadline:
        if not _process_record_matches(
            state,
            expected_executable=expected_executable,
            required_token=required_token,
        ):
            return True
        time.sleep(PROCESS_POLL_INTERVAL)
    return False


def _bounded_log_tail(path: Path, limit: int = 1000) -> str:
    try:
        return path.read_text(errors="replace").strip()[-limit:]
    except OSError:
        return ""


def _unverified_process_error(
    process: subprocess.Popen,
    *,
    label: str,
    expected_executable: str,
    log_path: Path,
) -> str:
    """Capture verification evidence and reap the exact child we just spawned."""
    snapshot = _process_snapshot(process.pid)
    observed = snapshot["executable"] if snapshot else "(unavailable)"
    returncode = process.poll()
    if returncode is None:
        process.terminate()
    try:
        waited = process.wait(timeout=PROCESS_STOP_TIMEOUT)
    except subprocess.TimeoutExpired:
        process.kill()
        waited = process.wait(timeout=PROCESS_KILL_TIMEOUT)
    returncode = waited if waited is not None else process.returncode
    tail = _bounded_log_tail(log_path) or "(no output)"
    return (
        f"could not verify the new {label} process "
        f"(expected executable {os.path.realpath(expected_executable)}, "
        f"observed {observed}, rc {returncode}): {tail}"
    )
DOMAIN_STATE_TIMEOUT = 15
DOMAIN_START_TIMEOUT = 30
DOMAIN_STOP_TIMEOUT = 60
DOMAIN_STOP_INTERVAL = 2
SNAPSHOT_COMMAND_TIMEOUT = 120
# `scp -s` (force the SFTP protocol) arrived in OpenSSH 8.7. An older client
# answers with a usage line naming the option, which is unreadable as a
# diagnosis unless we translate it.
SCP_SFTP_UNSUPPORTED = ("unknown option -- s", "illegal option -- s")
START_READINESS_TIMEOUT = 90
START_READINESS_INTERVAL = 2
MUTATION_LOCK_TIMEOUT = 5
TOOLCHAIN_CHECK_TIMEOUT = 20
# scp of a build artifact over a NAT link; generous but bounded.
TRANSFER_COMMAND_TIMEOUT = 300
BAKE_SHUTDOWN_TIMEOUT = 180
BAKE_SNAPSHOT_TIMEOUT = 300
# Reverting an internal snapshot rewrites the image about as much as writing
# it did, so the revert gets the bake's snapshot budget. A flat 60s reported
# `reset_result_unknown` for an offline revert of a baked image that libvirt
# finished in about 75s.
RESET_COMMAND_TIMEOUT = BAKE_SNAPSHOT_TIMEOUT
# `--off` against a LIVE snapshot does the revert AND a bounded graceful stop
# inside the one broker call, so the client budget has to cover both; a flat
# 130s expired mid-stop and reported `reset_result_unknown` for a reset that
# was in fact still running.
RESET_BROKER_BUDGET = (
    MUTATION_LOCK_TIMEOUT
    + RESET_COMMAND_TIMEOUT
    + DOMAIN_STATE_TIMEOUT
    + DOMAIN_STOP_TIMEOUT
    + DOMAIN_STATE_TIMEOUT
)
RESET_CLIENT_TIMEOUT = RESET_BROKER_BUDGET + 30
START_BROKER_BUDGET = (
    MUTATION_LOCK_TIMEOUT
    + DOMAIN_STATE_TIMEOUT
    + DOMAIN_START_TIMEOUT
    + START_READINESS_TIMEOUT
)
START_CLIENT_TIMEOUT = START_BROKER_BUDGET + 15
STOP_CLIENT_TIMEOUT = MUTATION_LOCK_TIMEOUT + DOMAIN_STOP_TIMEOUT + 30
RESTART_CLIENT_TIMEOUT = STOP_CLIENT_TIMEOUT + START_CLIENT_TIMEOUT
DEFAULT_CLIENT_TIMEOUT = 30
EXEC_CLIENT_TIMEOUT = 130
CAPTURE_CLIENT_TIMEOUT = 45
TRANSFER_CLIENT_TIMEOUT = (
    MUTATION_LOCK_TIMEOUT + TRANSFER_COMMAND_TIMEOUT + 30
)
BAKE_CLIENT_TIMEOUT = (
    MUTATION_LOCK_TIMEOUT
    + BAKE_SHUTDOWN_TIMEOUT
    + SNAPSHOT_COMMAND_TIMEOUT
    + BAKE_SNAPSHOT_TIMEOUT
    + 30
)
RESULT_SCHEMA_VERSION = 1
MAX_CAPTURE_BYTES = 16 * 1024 * 1024
CAPTURE_ARTIFACT_ROOT = (
    ports.ENGINE.parent / ".sc-state" / "local" / "vm-captures"
)
CAPTURE_MIME_TYPES = {
    "jpeg": "image/jpeg",
    "jpg": "image/jpeg",
    "png": "image/png",
    "ppm": "image/x-portable-pixmap",
}
# The hypervisor picks the screenshot encoding, not the file name: recent QEMU
# writes PNG where older builds wrote PPM (#1747). Name the bytes by content.
CAPTURE_MAGIC = (
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"\xff\xd8\xff", "jpeg"),
)

DOMAIN_STATES = {
    "blocked": "blocked",
    "crashed": "crashed",
    "in shutdown": "shutting_down",
    "no state": "unknown",
    "paused": "paused",
    "pmsuspended": "suspended",
    "running": "running",
    "shut off": "powered_off",
}
RESOURCE_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,31}\Z")


# -- config (instance.json `vm` block) ---------------------------------------

def read() -> dict | None:
    """The persisted vm block, or None if the fork has not configured one.

    A `vm` key that holds anything but an object (a string, a list) is read
    as an empty block: every verb then reports the fields it is missing,
    instead of failing on a value it cannot look a field up in."""
    block = ports.resolve(persist=False).get("vm")
    if block is None or isinstance(block, dict):
        return block
    return {}


RETIRED_VM_FIELDS = ("transfer_dir",)  # retired-compat (spec #232)


class BlockWriteError(Exception):
    """The vm block was not durably saved, or did not read back as written."""


def write(vm: dict | None) -> dict | None:
    """Persist (or clear) the vm block, preserving every other config key.

    Retired fields are dropped on the way through: the guest share is gone
    (spec #232), so a block that still carries one is written without it and
    the field never comes back.
    """
    if vm:
        vm = {k: v for k, v in vm.items() if k not in RETIRED_VM_FIELDS}
        ports.update({"vm": vm})
    else:
        ports.update({}, remove=("vm",))
    return vm


def write_block_and_confirm(block: dict) -> bool:
    """Persist the vm block and PROVE it reads back. Returns True if unchanged.

    Two things make a bare `write()` unsafe as the last word:

    1. `ports.resolve()` only returns the stored instance view when
       instance.json carries a persisted `port` key; without one it derives a
       fresh view that has no `vm` key at all. An install whose `ports ensure`
       never ran therefore accepts the write and then reads back NOTHING —
       observed on a scratch clone, where `vm-broker-up` said "nothing to
       serve" and `bake` said "missing required field(s)" against an
       instance.json that plainly held the block. Persisting the managed ports
       first closes that hole for every later reader.
    2. A write nobody reads back is a claim, not a fact. The round-trip is
       cheap and turns a silent half-write into a named failure.

    Raises BlockWriteError; never returns on a failed write.
    """
    wanted = {k: v for k, v in dict(block).items() if k not in RETIRED_VM_FIELDS}
    try:
        ports.resolve(persist=True)
    except Exception as exc:  # every failure here is the same failure
        raise BlockWriteError(
            f"the instance ports could not be persisted, so the vm block "
            f"would not be readable: {exc}"
        ) from exc
    if (read() or {}) == wanted:
        return True
    try:
        write(wanted)
    except Exception as exc:  # the caller only needs "it did not save"
        raise BlockWriteError(f"the vm block could not be saved: {exc}") from exc
    durable = read() or {}
    if durable != wanted:
        raise BlockWriteError(
            "the vm block did not read back as written (saved "
            f"{sorted(wanted)}, read {sorted(durable)}) — check "
            f"{ports.CONFIG}"
        )
    return False


# -- check primitives --------------------------------------------------------

def _run(argv: list[str], timeout: int = 30) -> tuple[bool, str]:
    try:
        # errors="replace": Windows guests emit non-UTF-8 constantly (UTF-16
        # files, OEM-codepage console output) — decode lossily, never raise.
        p = subprocess.run(argv, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode == 0, (p.stdout + p.stderr).strip()
    except FileNotFoundError as e:
        return False, f"command not found: {e.filename} — is it installed on the host?"
    except subprocess.TimeoutExpired:
        return False, f"timed out (>{timeout}s)"


# -- argv shapes (flag #806) -------------------------------------------------
#
# The `vm` and `remotes` blocks live in instance.json, which a sandboxed shell
# can write, and `/validate` takes a candidate block from the request body. A
# value from either becomes all or part of an argv element of a HOST command
# (`ssh`, `scp`, `virsh`, `ssh-keyscan`). An element that begins with `-` is
# read by that command as one of its own options, and a libvirt URI can name
# a program for virsh to run. So every such value is held to a shape here, and
# the builders below (`_ssh_argv`, `_scp_argv`, `_guest_spec`, `_tunnel_argv`,
# `_virsh`) refuse with ArgvRefused before any argv exists. `_missing` reports
# the same problem as each verb's ordinary failure, so a caller sees a result,
# never a traceback.

# One exception class for every seat: `./sc ts` raises it for the same reason.
ArgvRefused = ts.ArgvRefused

# A libvirt domain name. libvirt's own documentation asks for alphanumeric
# names; virt-install and virt-manager also write `_ . + : -`. No `/` (the
# name is also a file-name component) and never a leading `-`.
DOMAIN_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.+:-]{0,127}\Z")
# A LOCAL hypervisor only: `qemu:///system`, `qemu:///session`, `xen:///`.
# A remote URI (`driver+transport://host/...?param=`) is refused whole: its
# `ext` transport and its `command` parameter name a program that virsh runs
# on this host, and the broker's verbs are for the guest on this machine.
LIBVIRT_URI = re.compile(r"[a-z][a-z0-9]{0,15}:///[a-z]{0,16}\Z")
# Engine text that may begin a virsh argv element. Everything else in a virsh
# argv is a name or a value and may not begin with `-`. See `_virsh` for what
# this check cannot see.
VIRSH_FLAGS = frozenset({
    "--config", "--description", "--force", "--live", "--name", "--running",
    "--snapshotname", "--source",
})


# The account on a vm guest or a remote seat. This is NOT the tailnet rule
# (ts.USER_NAME): the guest is a Windows machine and a remote can be any
# account, so a space inside the name and letters outside ASCII are ordinary
# ("Test User", "tést"). Admitted: Unicode letters and digits, `_ . - +`, and
# single spaces between them; 1 to 128 characters; no `-` at the start of the
# name or of any word in it ("a -b": OpenSSH itself rejects that name, so it
# is refused here with the rule's own message). ssh reads an admitted name as
# exactly one user (checked with `ssh -G`). A combining mark is not a letter,
# so a name that needs one is refused.
#
# `@` stays refused. ssh splits `user@host` at the LAST `@` (seen with
# `ssh -G`), but how scp splits a spec that holds two has not been shown on
# a running client, and it must not be assumed.
# `:` and `/` would move where an scp spec's path starts; everything else
# left out (quotes, `$ % # ; & | \`, control characters, tabs, non-breaking
# and other Unicode spaces) has no place in an account name.
SEAT_USER = re.compile(r"(?!-)[\w.+-]+(?: (?!-)[\w.+-]+)*\Z")
SEAT_USER_MAX = 128
SEAT_USER_RULE = (
    "letters, digits and _ . - +, with single spaces allowed inside; 1 to "
    f"{SEAT_USER_MAX} characters; no '-' at the start of the name or of a "
    "word in it"
)
HOST_RULE = (
    "a host name, FQDN or IPv4 address: letters, digits and . _ -, starting "
    "and ending with a letter or digit; an IPv6 address and a trailing dot "
    "are not supported"
)
# Characters ssh does not read as part of ONE file name inside
# `-o UserKnownHostsFile=...` (each checked with `ssh -G`): whitespace
# splits the value into several files, `#` after a blank cuts it short,
# `%h` and `${VAR}` are expanded, a backslash is an escape, and a quote
# without its pair makes ssh exit 255. The key path, the value of `-i`, is
# taken whole and is not held to this.
KNOWN_HOSTS_REFUSED = "#%$\"'\\"


def valid_seat_user(value: object) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= SEAT_USER_MAX
            and bool(SEAT_USER.fullmatch(value)))


def _shown(value: object) -> str:
    """A refused value, bounded, for a message."""
    return repr(value)[:80]


def _has_control(value: str) -> bool:
    """NUL, a newline, a tab, an escape: nothing a name or a path holds, and
    a NUL makes the child process fail to start."""
    return any(ord(char) < 32 or ord(char) == 127 for char in value)


def path_problem(field: str, value: object) -> str | None:
    """Why a configured file path must not become an argv element, or None.

    Paths are compared after `~` expansion, as they are used. A path may hold
    non-ASCII text, and a KEY path may hold spaces (ssh takes the value of
    `-i` whole); it may not be empty, hold a control character or begin with
    `-`. A known-hosts path has a narrower rule: `known_hosts_problem`."""
    if not isinstance(value, str):
        return f"{field} must be a file path: {_shown(value)}"
    expanded = os.path.expanduser(value)
    if not expanded.strip() or _has_control(expanded) or expanded.startswith("-"):
        return (f"{field} is not a usable file path (empty, a control "
                f"character, or a leading '-'): {_shown(value)}")
    return None


def known_hosts_problem(field: str, value: object) -> str | None:
    """Why a known-hosts path must not be handed to ssh, or None.

    It travels inside `-o UserKnownHostsFile=<path>`, which ssh reads as a
    configuration line, not as one value: see KNOWN_HOSTS_REFUSED. So on top
    of the path rule it may hold no whitespace and none of those characters,
    judged after `~` expansion, as it is used."""
    if problem := path_problem(field, value):
        return problem
    expanded = os.path.expanduser(str(value).strip())
    if any(char.isspace() or char in KNOWN_HOSTS_REFUSED for char in expanded):
        return (f"{field} holds a character ssh does not read as part of one "
                "known-hosts file name (a space or other whitespace, or one "
                f"of # % $ \" ' \\): {_shown(value)}")
    return None


def user_problem(user: object, field: str = "ssh_user") -> str | None:
    """Why this account name must not become part of an argv element, or
    None. The seats' own rule, SEAT_USER."""
    if not valid_seat_user(user):
        return (f"{field} is not a valid account name ({SEAT_USER_RULE}): "
                f"{_shown(user)}")
    return None


def host_problem(host: object, field: str = "ssh_host") -> str | None:
    """Why this host must not become part of an argv element, or None.
    ts.HOST_NAME: a host name, FQDN or IPv4 address."""
    if not ts.valid_host(host):
        return f"{field} is not {HOST_RULE}: {_shown(host)}"
    return None


def destination_problem(user: object, host: object,
                        user_field: str = "ssh_user",
                        host_field: str = "ssh_host") -> str | None:
    """Why `user@host` must not become an argv element, or None.

    The user is held to the seats' own account rule (SEAT_USER) and the host
    to the one `./sc ts` uses (ts.HOST_NAME). Neither can begin with `-` or
    hold `@`, `:`, a control character or, a single space inside a user name
    apart, whitespace, so the destination is always exactly one user and one
    host. An IPv6 literal is not admitted: ssh needs it bare and scp needs it
    in brackets, so no single saved value ever worked for every verb of a
    seat.
    """
    return user_problem(user, user_field) or host_problem(host, host_field)


def ssh_destination(user: object, host: object) -> str:
    """`user@host` as ONE argv element of ssh or scp. ArgvRefused otherwise.

    Every ssh and scp destination in the vm, remote and adopt code comes from
    here, so a name that could be read as an option never reaches an argv.
    """
    if problem := destination_problem(user, host):
        raise ArgvRefused(problem)
    return f"{user}@{host}"


def host_argument(host: object) -> str:
    """A bare host name as ONE argv element (ssh-keyscan). ArgvRefused otherwise."""
    if problem := host_problem(host):
        raise ArgvRefused(problem)
    return str(host)


def _ssh_options_problem(cfg: dict) -> str | None:
    """Why the block's key and known-hosts paths must not be used, or None."""
    if problem := path_problem("ssh_key_path", cfg.get("ssh_key_path")):
        return problem
    known_hosts = cfg.get("known_hosts_path")
    if known_hosts is None or (isinstance(known_hosts, str) and not known_hosts.strip()):
        return None  # no pin: `_ssh_base_opts` falls back to accept-new
    return known_hosts_problem("known_hosts_path", known_hosts)


def _ssh_problem(cfg: dict) -> str | None:
    """Why the block's ssh fields must not become an ssh or scp argv, or None."""
    return (destination_problem(cfg.get("ssh_user"), cfg.get("ssh_host"))
            or _ssh_options_problem(cfg))


def _domain_problem(cfg: dict) -> str | None:
    """Why the block's domain and connection must not reach virsh, or None."""
    domain = cfg.get("domain")
    if not isinstance(domain, str) or not DOMAIN_NAME.fullmatch(domain):
        return ("domain is not a valid libvirt domain name (letters, digits "
                f"and _ . + : -): {_shown(domain)}")
    return libvirt_uri_problem(cfg.get("libvirt_uri"))


def libvirt_uri_problem(uri: object) -> str | None:
    """Why this `libvirt_uri` must not be handed to virsh, or None. Blank
    means "virsh's own default", and surrounding blanks are ignored, as
    `_virsh` drops them."""
    if uri is None or (isinstance(uri, str) and not uri.strip()):
        return None
    if not isinstance(uri, str) or not LIBVIRT_URI.fullmatch(uri.strip()):
        return ("libvirt_uri must name a local hypervisor such as "
                f"qemu:///system or qemu:///session: {_shown(uri)}")
    return None


# The unix-socket spelling of a local URI (`qemu+unix:///system`, optionally
# with `?socket=...`). Still refused: it is recognised only so a block saved
# before flag #806 can be pointed at the plain spelling of the same hypervisor.
_UNIX_SOCKET_URI = re.compile(r"([a-z][a-z0-9]{0,15})\+unix:///([a-z]{0,16})(\?.*)?\Z")


def libvirt_uri_repair(uri: object) -> str:
    """The `./sc vm init` command that replaces a refused saved `libvirt_uri`.

    `driver+unix:///path` becomes `driver:///path`, the same hypervisor through
    its default socket; anything else becomes `qemu:///system`, because a
    remote hypervisor is not supported at all."""
    match = _UNIX_SOCKET_URI.fullmatch(uri.strip()) if isinstance(uri, str) else None
    local = f"{match[1]}:///{match[2]}" if match else "qemu:///system"
    return f"./sc vm init --libvirt-uri {local} --no-verify"


def saved_block_problems(cfg: dict) -> list[tuple[str, str]]:
    """(problem, repair command) for each saved vm value every verb refuses.

    The shapes `_missing` applies before a verb builds an argv, checked one
    field at a time and only for fields the block holds: a block written by an
    older engine can hold a value that engine accepted and this one refuses,
    and every verb then fails on it (`./sc update` reports these). An absent
    field is not reported; the verbs already name what is missing."""
    checks = (
        ("domain", lambda value: _domain_problem({"domain": value})),
        ("libvirt_uri", libvirt_uri_problem),
        ("ssh_user", user_problem),
        ("ssh_host", host_problem),
        ("ssh_key_path", lambda value: path_problem("ssh_key_path", value)),
        ("known_hosts_path",
         lambda value: known_hosts_problem("known_hosts_path", value)),
    )
    found = []
    for field, check in checks:
        value = cfg.get(field)
        if value is None or (isinstance(value, str) and not value.strip()):
            continue
        if problem := check(value):
            repair = (libvirt_uri_repair(value) if field == "libvirt_uri" else
                      f"./sc vm init --{field.replace('_', '-')} VALUE --no-verify")
            found.append((problem, repair))
    return found


SSH_FIELDS = frozenset({"ssh_host", "ssh_user", "ssh_key_path"})


def _missing(cfg: dict, *fields: str) -> str | None:
    """Why `cfg` cannot serve a verb that needs `fields`, or None.

    Every verb asks this before it builds an argv, so it is where a missing
    field AND a field of the wrong shape become that verb's ordinary failure
    result. A verb that names `domain` is about to call virsh, so the domain
    and `libvirt_uri` are checked; one that names an ssh field is about to
    call ssh or scp, so the destination and the two paths are.
    """
    absent = [f for f in fields if not str(cfg.get(f, "")).strip()]
    if absent:
        return "missing required field(s): " + ", ".join(absent)
    if "domain" in fields and (problem := _domain_problem(cfg)):
        return problem
    if SSH_FIELDS.intersection(fields) and (problem := _ssh_problem(cfg)):
        return problem
    return None


def _domain(cfg: dict) -> str:
    """The configured domain as ONE virsh argv element. ArgvRefused otherwise."""
    if problem := _domain_problem(cfg):
        raise ArgvRefused(problem)
    return str(cfg["domain"])


def _virsh(cfg: dict, *args: str) -> list[str]:
    """A virsh argv against the configured connection. `libvirt_uri` in the vm
    block selects the hypervisor — set it to `qemu:///system` for a system-scope
    domain, which the default `qemu:///session` cannot see. Absent, virsh uses
    its own default (the `LIBVIRT_DEFAULT_URI` env var, else `qemu:///session`).

    The one place a virsh argv is built, so the rules live here (flag #806):
    the URI names a local hypervisor, no element holds a control character,
    and an element may begin with `-` only when it is one of the engine's own
    flags (VIRSH_FLAGS). A domain, snapshot or network name that begins with
    `-` would be read by virsh as an option. ArgvRefused otherwise.

    That allowance is by VALUE: this function cannot tell a flag the engine
    wrote from a name that is spelled exactly like one. The block's domain
    and snapshot, and a snapshot name from a request, are held to shapes that
    cannot begin with `-`. A name that comes back from virsh itself (a
    snapshot or network made outside the engine) is not, so the caller must
    drop one that begins with `-` before it gets here, as `do_snapshot_list`
    does.
    """
    if problem := libvirt_uri_problem(cfg.get("libvirt_uri")):
        raise ArgvRefused(problem)
    uri = str(cfg.get("libvirt_uri") or "").strip()
    for arg in args:
        if not isinstance(arg, str) or not arg or _has_control(arg):
            raise ArgvRefused(
                f"virsh: an argument is empty or holds a control character: "
                f"{_shown(arg)}")
        if arg.startswith("-") and arg not in VIRSH_FLAGS:
            raise ArgvRefused(
                f"virsh: an argument would be read as an option: {_shown(arg)}")
    return ["virsh", *(["--connect", uri] if uri else []), *args]


def repo_root() -> Path:
    """The fork checkout that owns this engine — the containment root for
    push/pull and the directory `.subfloor/winbox.json` is resolved against.
    Same derivation instance.json uses (ports.ENGINE is `<repo>/.super-coder`)."""
    return ports.ENGINE.parent.resolve()


def _ssh_port(cfg: dict) -> int:
    port = cfg.get("ssh_port", 22)
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        return 22
    return port


def _ssh_base_opts(cfg: dict) -> list[str]:
    """The ssh/scp options shared by every guest call.

    BatchMode keeps it non-interactive (no password/passphrase prompt can hang
    the broker). A pinned `known_hosts_path` (written by `adopt` after first
    contact) upgrades host-key checking to strict; without one we keep
    accept-new so a hand-linked guest still works on first use.

    Both paths come from the vm block. Neither may hold a control character,
    and the key path, an argv element of its own, may not begin with `-`
    (ArgvRefused). ssh reads the value of `-o` as one configuration line: a
    newline there cannot start a second option, it only cuts the value short.
    But a line is not one value, so the known-hosts path is also held to
    `known_hosts_problem`.
    """
    if problem := _ssh_options_problem(cfg):
        raise ArgvRefused(problem)
    key = os.path.expanduser(str(cfg.get("ssh_key_path", "")))
    known_hosts = str(cfg.get("known_hosts_path", "") or "").strip()
    options = [
        "-i", key,
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=10",
    ]
    if known_hosts:
        options += [
            "-o", f"UserKnownHostsFile={os.path.expanduser(known_hosts)}",
            "-o", "StrictHostKeyChecking=yes",
        ]
    else:
        options += ["-o", "StrictHostKeyChecking=accept-new"]
    return options


def _ssh_argv(cfg: dict, remote: str) -> list[str]:
    """An ssh invocation against the configured guest.

    `--` after the destination ends option parsing. ssh keeps reading options
    after the destination, so without it a `remote` that begins with `-`
    (an exec command, a declared toolchain check) would be taken as an option
    of the HOST's ssh client instead of being sent to the guest (flag #806).
    The client consumes the `--`; the guest receives `remote` unchanged, so
    nothing about how its shell reads the command is different.

    `--` cannot protect the destination itself, which comes before it:
    `ssh_destination` holds the user and host to a name shape, so that
    element is never an option either. A NUL in `remote` is refused here
    because no process can be started with one. ArgvRefused in both cases.
    """
    destination = ssh_destination(cfg.get("ssh_user"), cfg.get("ssh_host"))
    if "\0" in str(remote):
        raise ArgvRefused("the remote command holds a NUL byte")
    return [
        "ssh", *_ssh_base_opts(cfg),
        "-p", str(_ssh_port(cfg)),
        destination, "--", remote,
    ]


def _scp_unsupported(output: str) -> dict | None:
    """The host's scp is older than 8.7, so `-s` does not exist. Say that."""
    lowered = str(output or "").lower()
    if not any(marker in lowered for marker in SCP_SFTP_UNSUPPORTED):
        return None
    return {
        "ok": False,
        "error": "scp_unsupported",
        "output": (
            "this host's scp does not accept -s (force SFTP), which push and "
            "pull require for a Windows guest: OpenSSH 8.7 or newer is the "
            f"floor. Install a newer OpenSSH client on the host.\n{output}"
        ),
    }


def _scp_argv(cfg: dict, *args: str) -> list[str]:
    """An scp invocation against the configured guest, same auth as _ssh_argv.

    `-s` forces the SFTP protocol explicitly. That choice is load-bearing for a
    WINDOWS guest: the legacy scp protocol hands the remote path to the guest's
    default shell (cmd.exe), so a path would need shell quoting and would be
    re-decoded through the console code page — which mangles non-ASCII file
    names. Under SFTP no shell runs, so the remote spec is
    `user@host:<path>` with the path passed VERBATIM (unquoted): backslashes,
    spaces and non-ASCII survive byte-exact. `--` ends option parsing so a path
    beginning with `-` can never become a flag. A NUL in a path is refused
    (ArgvRefused): no process can be started with one.
    """
    if any("\0" in str(arg) for arg in args):
        raise ArgvRefused("a transfer path holds a NUL byte")
    return [
        "scp", *_ssh_base_opts(cfg),
        "-s",
        "-P", str(_ssh_port(cfg)),
        "--", *args,
    ]


def _trim_workspace(value: str) -> str:
    """Drop a trailing separator so `<workspace>\\<name>` never doubles it —
    except at a drive root, where `C:\\` trimmed to `C:` would mean "whatever
    directory that drive is currently on", not the root."""
    trimmed = value.rstrip("\\")
    if not trimmed or trimmed.endswith(":"):
        return trimmed + "\\" if trimmed else value
    return trimmed


def _workspace(cfg: dict) -> str:
    """The guest working directory: the vm block's value, else the fork's
    winbox profile, else the engine default."""
    declared = str(cfg.get("workspace", "") or "").strip()
    if declared:
        return _trim_workspace(declared)
    try:
        return str(winbox.load(repo_root())["workspace"])
    except winbox.WinboxConfigError:
        return winbox.DEFAULT_WORKSPACE


# -- the four checks ---------------------------------------------------------

def _check_domain(cfg: dict) -> tuple[bool, str]:
    if m := _missing(cfg, "domain"):
        return False, m
    return _run(_virsh(cfg, "dominfo", _domain(cfg)), timeout=15)


def _check_ssh(cfg: dict) -> tuple[bool, str]:
    if m := _missing(cfg, "ssh_host", "ssh_user", "ssh_key_path"):
        return False, m
    return _run(_ssh_argv(cfg, "echo ok"), timeout=20)


def _check_snapshot(cfg: dict) -> tuple[bool, str]:
    if m := _missing(cfg, "domain", "snapshot"):
        return False, m
    if not _valid_resource_name(cfg["snapshot"]):
        return False, _snapshot_name_error(cfg["snapshot"])["output"]
    ok, out = _run(
        _virsh(cfg, "snapshot-info", _domain(cfg),
               "--snapshotname", cfg["snapshot"]), timeout=15)
    if not ok and "Domain snapshot not found" in out:
        return False, (f"snapshot '{cfg['snapshot']}' not found on domain "
                       f"'{cfg['domain']}' — create the clean snapshot first.\n{out}")
    return ok, out


def _check_toolchain(cfg: dict) -> tuple[bool, str]:
    """Run the fork's declared `checks` from .subfloor/winbox.json over ssh.

    Verify-only: nothing is installed. A fork that declares no checks passes —
    the profile, not the engine, decides what "provisioned" means.
    """
    if m := _missing(cfg, "ssh_host", "ssh_user", "ssh_key_path"):
        return False, m
    try:
        profile = winbox.load(repo_root())
    except winbox.WinboxConfigError as exc:
        return False, f"[{exc.code}] {exc.message}"
    checks = profile["checks"]
    if not checks:
        return True, "no checks declared"
    passed = []
    for check in checks:
        ok, out = _run(_ssh_argv(cfg, check), timeout=TOOLCHAIN_CHECK_TIMEOUT)
        if not ok:
            return False, (
                f"declared check failed: {check}\n{out}\n"
                "provision the guest (./sc vm adopt) or install it over "
                "./sc vm exec, then re-bake the snapshot."
            )
        passed.append(f"{check}: {out.splitlines()[0] if out.strip() else 'ok'}")
    return True, (
        f"{len(passed)} declared check(s) passed\n" + "\n".join(passed)
    )


_CHECKS = {
    "domain": _check_domain,
    "ssh": _check_ssh,
    "snapshot": _check_snapshot,
    "toolchain": _check_toolchain,
}


def validate(check: str, cfg: dict) -> dict | None:
    """Run one live check against the CANDIDATE config in `cfg` (the in-progress
    wizard form, not necessarily what is saved). Returns {ok, output, check} or
    None for an unknown check name (→ 404 at the API layer)."""
    fn = _CHECKS.get(check)
    if fn is None:
        return None
    try:
        ok, out = fn(cfg if isinstance(cfg, dict) else {})
    except ArgvRefused as refused:  # a candidate value of the wrong shape
        ok, out = False, str(refused)
    return {"ok": ok, "output": out or "(no output)", "check": check}


# -- the loop verbs (host-side; the broker exposes these over the socket) -----
#
# Verbs operate on the SAVED `vm` block — windows_devkit names a command, not a
# config. (validate() above is the exception: it tests a CANDIDATE block the
# wizard passes in, before it is saved.)

EXEC_TIMEOUT_MAX = 86400  # one day


def _exec_timeout(value: object) -> int | None:
    """An exec timeout as whole seconds, 1 to EXEC_TIMEOUT_MAX, or None when
    it is not such a number. The broker passes on what the request body held."""
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        return None
    try:
        seconds = int(value)
    except (ValueError, OverflowError):
        return None
    return seconds if 1 <= seconds <= EXEC_TIMEOUT_MAX else None


def do_exec(command: str, timeout: object = 120) -> dict:
    """Run one command in the guest over SSH. Returns {ok, ran, exit, stdout, stderr}."""
    seconds = _exec_timeout(timeout)
    if seconds is None:
        return {
            "ok": False,
            "error": "exec_validation_failed",
            "exit": -1,
            "stdout": "",
            "stderr": ("exec: timeout must be a number of seconds from 1 "
                       f"to {EXEC_TIMEOUT_MAX}"),
        }
    timeout = seconds
    cfg = read() or {}
    if m := _missing(cfg, "ssh_host", "ssh_user", "ssh_key_path"):
        return {
            "ok": False,
            "error": "exec_validation_failed",
            "exit": -1,
            "stdout": "",
            "stderr": m,
        }
    if not str(command).strip():
        return {
            "ok": False,
            "error": "exec_validation_failed",
            "exit": -1,
            "stdout": "",
            "stderr": "exec: empty command",
        }
    if "\0" in str(command):
        return {
            "ok": False,
            "error": "exec_validation_failed",
            "exit": -1,
            "stdout": "",
            "stderr": "exec: the command holds a NUL byte",
        }
    try:
        # errors="replace": guest output is routinely non-UTF-8 (UTF-16 files,
        # OEM codepages). A strict decode turned the whole exec into a 500 with
        # no exit code or partial output (#261) — lossy beats fatal here; callers
        # needing byte-exact output base64 it guest-side.
        # The broker's exec verb deliberately accepts an arbitrary guest command;
        # _ssh_argv builds a fixed host-side ssh argv and never invokes a host shell.
        p = subprocess.run(_ssh_argv(cfg, command),  # codeql[py/command-line-injection]
                           capture_output=True,
                           text=True, encoding="utf-8", errors="replace",
                           timeout=timeout)
        return {"ok": p.returncode == 0, "ran": True, "exit": p.returncode,
                "stdout": p.stdout, "stderr": p.stderr}
    except FileNotFoundError as e:
        return {
            "ok": False,
            "error": "exec_unavailable",
            "exit": 127,
            "stdout": "",
            "stderr": (
                f"command not found: {e.filename} — is ssh installed on the host?"
            ),
        }
    except subprocess.TimeoutExpired:
        return {
            "ok": False,
            "error": "exec_timeout",
            "exit": 124,
            "stdout": "",
            "stderr": f"timed out (>{timeout}s)",
        }


def _domain_state(cfg: dict) -> tuple[bool, str]:
    """Return a stable state from virsh stdout; stderr diagnostics are not state."""
    try:
        process = subprocess.run(
            _virsh(cfg, "domstate", _domain(cfg)),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=DOMAIN_STATE_TIMEOUT,
        )
    except ArgvRefused as refused:
        return False, str(refused)
    except FileNotFoundError as exc:
        return (
            False,
            f"command not found: {exc.filename} — is it installed on the host?",
        )
    except subprocess.TimeoutExpired:
        return False, f"timed out (>{DOMAIN_STATE_TIMEOUT}s)"
    if process.returncode != 0:
        return False, (process.stdout + process.stderr).strip()
    lines = [
        line.strip().lower()
        for line in process.stdout.splitlines()
        if line.strip()
    ]
    return True, DOMAIN_STATES.get(lines[0], "unknown") if lines else "unknown"


def _ssh_ready(cfg: dict, timeout: int = 10) -> tuple[bool, str | None]:
    try:
        argv = _ssh_argv(cfg, "echo ok")
    except ArgvRefused as refused:
        return False, str(refused)
    ok, output = _run(argv, timeout=timeout)
    return ok, None if ok else (output or "SSH readiness probe failed")


def _wait_for_ssh(cfg: dict, wait: int = START_READINESS_TIMEOUT,
                  interval: int = START_READINESS_INTERVAL) -> tuple[bool, int, str | None]:
    """Paced, bounded readiness loop owned by the non-resetting start verb."""
    deadline = time.monotonic() + max(1, wait)
    attempts = 0
    last_error: str | None = None
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, attempts, last_error
        attempts += 1
        ready, last_error = _ssh_ready(cfg, timeout=max(1, min(10, int(remaining))))
        if ready:
            return True, attempts, None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False, attempts, last_error
        time.sleep(min(interval, remaining))


def do_status() -> dict:
    """Observe broker-owned VM state without starting, restarting, or resetting."""
    cfg = read() or {}
    if not cfg:
        return {"ok": False, "error": "vm_not_linked", "output": NOT_LINKED_MESSAGE}
    if m := _missing(cfg, "domain", "ssh_host", "ssh_user", "ssh_key_path"):
        return {"ok": False, "output": m}
    state_ok, state = _domain_state(cfg)
    if not state_ok:
        return {"ok": False, "output": state, "domain_state": "unknown"}
    ssh_ready, ssh_error = _ssh_ready(cfg)
    tunnel = mcp_status()
    return {
        "ok": True,
        "domain": str(cfg["domain"]),
        "domain_state": state,
        "ssh_ready": ssh_ready,
        "ssh_error": ssh_error,
        "mcp_tunnel_running": bool(tunnel["running"]),
        "mcp_tunnel_listening": bool(tunnel.get("listening")),
        "mcp_tunnel_unverified": bool(tunnel.get("unverified")),
    }


def _start_domain(cfg: dict) -> tuple[bool, str, bool, str]:
    """Bring `cfg`'s domain to `running` WITHOUT any SSH-readiness wait.

    Returns (ok, state, started, output). Factored out of `do_start` because
    `vm adopt` needs the same power-on but must not wait for ssh: on a bare
    guest there is no key yet, so readiness is a TCP probe, not an `echo ok`.
    """
    if m := _missing(cfg, "domain"):
        return False, "unknown", False, m
    state_ok, state = _domain_state(cfg)
    if not state_ok:
        return False, "unknown", False, state
    if state == "powered_off":
        ok, output = _run(
            _virsh(cfg, "start", _domain(cfg)), timeout=DOMAIN_START_TIMEOUT
        )
        if not ok:
            return False, state, False, output or "failed to start the VM"
        return True, "running", True, output
    if state != "running":
        return False, state, False, (
            f"domain is {state}; start only handles powered_off or running"
        )
    return True, state, False, ""


def do_start(wait: int = START_READINESS_TIMEOUT) -> dict:
    """Start only an off domain, then own the bounded SSH-readiness wait."""
    cfg = read() or {}
    if m := _missing(cfg, "domain", "ssh_host", "ssh_user", "ssh_key_path"):
        return {"ok": False, "output": m, "domain_state": "unknown", "attempts": 0}
    ok, state, started, output = _start_domain(cfg)
    if not ok:
        if state == "unknown":
            return {
                "ok": False, "output": output,
                "domain_state": "unknown", "attempts": 0,
            }
        return {
            "ok": False,
            "output": output,
            "domain": str(cfg["domain"]),
            "domain_state": state,
            "started": False,
            "attempts": 0,
            "last_readiness_error": None,
        }

    ready, attempts, last_error = _wait_for_ssh(cfg, wait=wait)
    return {
        "ok": ready,
        "output": (
            f"SSH ready after {attempts} attempt(s)"
            if ready else f"SSH was not ready within {wait}s"
        ),
        "domain": str(cfg["domain"]),
        "domain_state": state,
        "started": started,
        "attempts": attempts,
        "last_readiness_error": last_error,
    }


def do_stop(force: bool = False, wait: int = DOMAIN_STOP_TIMEOUT) -> dict:
    """Stop the configured domain and confirm that it is powered off."""
    cfg = read() or {}
    if m := _missing(cfg, "domain"):
        return {"ok": False, "output": m, "domain_state": "unknown"}
    state_ok, state = _domain_state(cfg)
    if not state_ok:
        return {"ok": False, "output": state, "domain_state": "unknown"}
    domain = _domain(cfg)
    if state == "powered_off":
        return {
            "ok": True,
            "output": f"domain '{domain}' is already powered off",
            "domain": domain,
            "domain_state": state,
            "stopped": False,
            "forced": False,
        }
    verb = "destroy" if force else "shutdown"
    ok, output = _run(_virsh(cfg, verb, domain), timeout=DOMAIN_STATE_TIMEOUT)
    if not ok:
        return {
            "ok": False,
            "output": output or f"failed to {verb} the VM",
            "domain": domain,
            "domain_state": state,
            "forced": force,
        }
    deadline = time.monotonic() + max(1, wait)
    last_state = state
    while time.monotonic() < deadline:
        state_ok, last_state = _domain_state(cfg)
        if state_ok and last_state == "powered_off":
            return {
                "ok": True,
                "output": output or f"domain '{domain}' powered off",
                "domain": domain,
                "domain_state": last_state,
                "stopped": True,
                "forced": force,
            }
        time.sleep(min(DOMAIN_STOP_INTERVAL, max(0, deadline - time.monotonic())))
    return {
        "ok": False,
        "error": "stop_timeout",
        "output": f"domain did not power off within {wait}s",
        "domain": domain,
        "domain_state": last_state if state_ok else "unknown",
        "forced": force,
    }


def do_restart() -> dict:
    """Gracefully stop the configured domain, then reuse start readiness."""
    stopped = do_stop()
    if not stopped.get("ok"):
        return stopped
    started = do_start()
    if not started.get("ok"):
        return started
    return {**started, "restarted": True}


def _valid_resource_name(name: object) -> bool:
    return isinstance(name, str) and bool(RESOURCE_NAME.fullmatch(name))


def _snapshot_name_error(name: object) -> dict:
    return {
        "ok": False,
        "error": "snapshot_name_invalid",
        "output": (
            "snapshot name must match [a-z0-9][a-z0-9-]{0,31}: "
            f"{name!r}"
        ),
    }


def _snapshot_creation_time(output: str) -> str | None:
    for line in output.splitlines():
        label, separator, value = line.partition(":")
        if separator and label.strip().lower() == "creation time":
            return value.strip() or None
    return None


def do_snapshot_list() -> dict:
    cfg = read() or {}
    if m := _missing(cfg, "domain"):
        return {"ok": False, "output": m}
    domain = _domain(cfg)
    ok, output = _run(
        _virsh(cfg, "snapshot-list", domain, "--name"),
        timeout=DOMAIN_STATE_TIMEOUT,
    )
    if not ok:
        return {"ok": False, "output": output or "snapshot list failed"}
    names = [line.strip() for line in output.splitlines() if line.strip()]
    current_ok, current_output = _run(
        _virsh(cfg, "snapshot-current", domain, "--name"),
        timeout=DOMAIN_STATE_TIMEOUT,
    )
    current = current_output.strip() if current_ok else None
    snapshots = []
    # A snapshot made outside the engine can be named anything, including
    # exactly like one of the engine's own virsh flags, which `_virsh` could
    # not tell apart. A name that begins with `-` is therefore never handed
    # back to virsh: it is reported as skipped. No engine verb can create,
    # delete or revert to such a name either (the snapshot name rule).
    skipped = [name for name in names if name.startswith("-")]
    for name in names:
        if name in skipped:
            continue
        info_ok, info = _run(
            _virsh(cfg, "snapshot-info", domain, "--snapshotname", name),
            timeout=DOMAIN_STATE_TIMEOUT,
        )
        if not info_ok:
            return {
                "ok": False,
                "output": info or f"could not inspect snapshot '{name}'",
            }
        snapshots.append({
            "name": name,
            "creation_time": _snapshot_creation_time(info),
            "current": name == current,
        })
    result = {"ok": True, "domain": domain, "snapshots": snapshots}
    if skipped:
        result["skipped"] = skipped
        result["output"] = (
            f"skipped {len(skipped)} snapshot name(s) that begin with '-', "
            "which virsh would read as options: " + ", ".join(skipped)
        )
    return result


def do_snapshot_create(name: str) -> dict:
    """Snapshot the domain in whatever state it is in (spec #232).

    A RUNNING domain gets a live internal snapshot — memory included, no
    `--disk-only` — so a shell can checkpoint mid-session and come back to the
    same desktop. Some hosts refuse that (UEFI pflash, non-migratable CPU
    flags); libvirt's refusal is surfaced as `snapshot_live_unsupported` with
    the virsh text, and the fix is to `stop` first and snapshot offline.
    """
    if not _valid_resource_name(name):
        return _snapshot_name_error(name)
    cfg = read() or {}
    if m := _missing(cfg, "domain"):
        return {"ok": False, "output": m}
    state_ok, state = _domain_state(cfg)
    if not state_ok:
        return {"ok": False, "output": state, "domain_state": "unknown"}
    domain = _domain(cfg)
    live = state == "running"
    ok, output = _run(
        _virsh(cfg, "snapshot-create-as", domain, name),
        timeout=SNAPSHOT_COMMAND_TIMEOUT,
    )
    if not ok and live:
        return {
            "ok": False,
            "error": "snapshot_live_unsupported",
            "output": (
                (output or "virsh refused the live snapshot") + "\n"
                "this host cannot take a live internal snapshot of a running "
                "domain — run `./sc vm stop` first, then snapshot offline."
            ),
            "domain": domain,
            "domain_state": state,
            "snapshot": name,
        }
    return {
        "ok": ok,
        "output": output or (f"created snapshot '{name}'" if ok else "snapshot create failed"),
        "domain": domain,
        "domain_state": state,
        "snapshot": name,
    }


def do_snapshot_delete(name: str) -> dict:
    if not _valid_resource_name(name):
        return _snapshot_name_error(name)
    cfg = read() or {}
    if m := _missing(cfg, "domain", "snapshot"):
        return {"ok": False, "output": m}
    if name == str(cfg["snapshot"]):
        return {
            "ok": False,
            "error": "snapshot_protected",
            "output": f"refusing to delete configured snapshot '{name}'",
            "snapshot": name,
        }
    domain = _domain(cfg)
    ok, output = _run(
        _virsh(cfg, "snapshot-delete", domain, "--snapshotname", name),
        timeout=SNAPSHOT_COMMAND_TIMEOUT,
    )
    return {
        "ok": ok,
        "output": output or (f"deleted snapshot '{name}'" if ok else "snapshot delete failed"),
        "domain": domain,
        "snapshot": name,
    }


def do_reset(running: bool = True, snapshot: str | None = None) -> dict:
    """Revert to a snapshot and confirm the domain reached the asked-for state.

    `running=True` leaves the domain RUNNING after the revert — START a run
    from a clean booted box, or come straight back to a live checkpoint.
    `running=False` leaves it OFF — END a run clean *and* powered down in one
    op, so the 12 GB guest doesn't idle on the host; the outcome is reported
    as `reset_outcome`.

    An OFFLINE snapshot reverts powered-off, so `--running` is what boots it.
    A LIVE snapshot restores memory and the domain is already running, so
    `--running` is redundant there but harmless; `running=False` performs the
    bounded graceful stop after the revert."""
    cfg = read() or {}
    if m := _missing(cfg, "domain", "snapshot"):
        return {"ok": False, "output": m}
    selected = snapshot or str(cfg["snapshot"])
    if not _valid_resource_name(selected):
        return _snapshot_name_error(selected)
    argv = _virsh(cfg, "snapshot-revert", _domain(cfg),
                  "--snapshotname", selected)
    if running:
        argv.append("--running")
    ok, out = _run(argv, timeout=RESET_COMMAND_TIMEOUT)
    forced = False
    if not ok and "requires --force" in out:
        # Reverting to a snapshot libvirt considers risky (an inactive
        # snapshot of a running domain, or one taken by an older libvirt)
        # is refused with exactly this text and permitted with --force.
        # The guest is a disposable test box and reset is the whole point
        # of the verb (decision #372), so take the retry once and say so.
        ok, out = _run([*argv, "--force"], timeout=RESET_COMMAND_TIMEOUT)
        forced = ok
    state_ok, observed = _domain_state(cfg)
    if ok and not running and state_ok and observed not in ("powered_off", "unknown"):
        # A LIVE snapshot restores a running domain; `--off` still promises a
        # powered-off box, so take the bounded graceful stop here and report
        # the reset outcome from the state we actually observe afterwards.
        stopped = do_stop()
        observed = str(stopped.get("domain_state", "unknown"))
        state_ok = observed != "unknown"
        if not stopped.get("ok"):
            out = str(stopped.get("output") or out)
    expected = "running" if running else "powered_off"
    domain_state = observed if state_ok else "unknown"

    if not ok:
        timed_out = out == f"timed out (>{RESET_COMMAND_TIMEOUT}s)"
        return {
            "ok": False,
            "output": (
                f"the snapshot reset could not be confirmed before the "
                f"{RESET_COMMAND_TIMEOUT}s command timeout"
                if timed_out else out or "the snapshot revert was rejected"
            ),
            "domain": str(cfg["domain"]),
            "snapshot": selected,
            "domain_state": domain_state,
            "reset_outcome": "unknown" if timed_out else "rejected",
        }
    if not state_ok:
        return {
            "ok": False,
            "output": (
                "the snapshot reset result could not be confirmed because "
                "the final domain state could not be observed"
            ),
            "domain": str(cfg["domain"]),
            "snapshot": selected,
            "domain_state": "unknown",
            "reset_outcome": "unknown",
        }
    if observed != expected:
        return {
            "ok": False,
            "output": (
                f"snapshot reset did not reach the expected domain state; "
                f"observed {observed}, expected {expected}"
            ),
            "domain": str(cfg["domain"]),
            "snapshot": selected,
            "domain_state": observed,
            "reset_outcome": "state_mismatch",
        }
    state = "running" if running else "powered off"
    note = " (libvirt required --force; retried once)" if forced else ""
    return {
        "ok": True,
        "output": (out or f"reverted '{cfg['domain']}' to '{selected}' ({state})")
        + note,
        "domain": str(cfg["domain"]),
        "snapshot": selected,
        "domain_state": observed,
        "reset_outcome": "confirmed",
    }


def do_bake(name: str | None = None, shutdown_timeout: int = BAKE_SHUTDOWN_TIMEOUT,
            cfg: dict | None = None) -> dict:
    """(Re)bake the baseline snapshot: graceful shutdown -> delete the old
    snapshot of the same name -> snapshot-create-as OFFLINE.

    `name` redefines which snapshot is the baseline: the vm block's `snapshot`
    is updated to it, so `reset` returns here from now on. Omit it to re-bake
    the configured baseline in place.

    A broker verb since spec #232 (decision #372): the guest is a disposable
    test box holding no data, every shell can restore any snapshot in seconds,
    and a shell that has just installed a toolchain needs to make it the
    baseline without waiting for the operator.

    `cfg` overrides the saved block. `adopt` passes the block it has just
    written so the baseline is taken against THAT guest even if the saved
    block cannot be read back for any reason.
    """
    cfg = dict(cfg) if cfg else (read() or {})
    if m := _missing(cfg, "domain", "snapshot"):
        return {"ok": False, "output": m}
    if name is not None and not _valid_resource_name(name):
        return _snapshot_name_error(name)
    # The configured baseline becomes a virsh argument too, so it is held to
    # the same shape as a name the caller sends.
    if name is None and not _valid_resource_name(cfg["snapshot"]):
        return _snapshot_name_error(cfg["snapshot"])
    dom = _domain(cfg)
    snap = str(name or cfg["snapshot"])
    steps = []

    ok, state = _run(_virsh(cfg, "domstate", dom), timeout=DOMAIN_STATE_TIMEOUT)
    if not ok:
        return {"ok": False, "output": state}
    if "shut off" not in state:
        ok, out = _run(_virsh(cfg, "shutdown", dom), timeout=DOMAIN_STATE_TIMEOUT)
        if not ok:
            return {"ok": False, "output": out}
        steps.append("graceful shutdown sent")
        deadline = time.monotonic() + shutdown_timeout
        while time.monotonic() < deadline:
            ok, state = _run(
                _virsh(cfg, "domstate", dom), timeout=DOMAIN_STATE_TIMEOUT
            )
            if ok and "shut off" in state:
                break
            time.sleep(3)
        else:
            return {"ok": False, "output":
                    f"guest did not shut off within {shutdown_timeout}s (state: "
                    f"{state.strip()}) — the baseline snapshot must be OFFLINE. "
                    f"Shut it down in the guest and re-run ./sc vm bake"}

    ok, _out = _run(_virsh(cfg, "snapshot-info", dom, "--snapshotname", snap),
                    timeout=DOMAIN_STATE_TIMEOUT)
    if ok:  # an old bake exists — replace, never stack
        ok, out = _run(_virsh(cfg, "snapshot-delete", dom,
                              "--snapshotname", snap),
                       timeout=SNAPSHOT_COMMAND_TIMEOUT)
        if not ok:
            return {"ok": False, "output": out}
        steps.append(f"deleted old '{snap}'")

    ok, out = _run(_virsh(cfg, "snapshot-create-as", dom, snap, "--description",
                          "pristine OS + toolchain (sc vm bake)"),
                   timeout=BAKE_SNAPSHOT_TIMEOUT)
    if not ok:
        return {"ok": False, "output": out}
    steps.append(f"baked '{snap}' (offline)")
    rebased = False
    if snap != str(cfg["snapshot"]):
        try:
            write({**cfg, "snapshot": snap})
        except OSError as exc:
            return {"ok": False, "error": "bake_config_write_failed",
                    "output": f"baked '{snap}' but the vm block could not be "
                              f"updated to it: {exc}",
                    "domain": dom, "snapshot": snap}
        rebased = True
        steps.append(f"vm block baseline is now '{snap}'")
    return {"ok": True,
            "output": "; ".join(steps) + " — guest left powered off",
            "domain": dom,
            "domain_state": "powered_off",
            "snapshot": snap,
            "baseline_updated": rebased}


def _transfer_roots() -> tuple[Path, Path]:
    """The two local roots push/pull may read from or write into."""
    root = repo_root()
    return root, (root / ".sc-state" / "local").resolve()


# Carved OUT of the roots above.
#
# `.sc-state/local/vm/` holds the adoption private key and the pinned
# known-hosts file. They sit inside `.sc-state/local`, so containment alone
# would let a caller push the key into the guest or pull a guest file over
# it - and the whole access model is that key material never leaves the host
# (decision #353). The engine directory and the repository's own object store
# are pull-side exclusions that matter as much: a pull destination in either
# rewrites the running engine, or the repository itself, from guest bytes.
# `.sc-state/local/remotes/` holds the known-hosts files the broker pins for
# named remotes; a pull must not overwrite a pin with bytes from a remote.
#
# `./sc vm` and `./sc remote` share these through `transfer_path` so the two
# transfer paths cannot drift apart. This is key hygiene - a key is never
# copied to a guest or overwritten from one - not a boundary that confines
# the caller.
_PUSH_EXCLUDED = ((".sc-state", "local", "vm"),)
_PULL_EXCLUDED = (
    (".sc-state", "local", "vm"),
    (".sc-state", "local", "remotes"),
    (".super-coder",),
    (".git",),
)


def _inside(path: Path, roots: tuple[Path, ...]) -> bool:
    return any(path == root or path.is_relative_to(root) for root in roots)


def _excluded(path: Path, excluded: tuple[tuple[str, ...], ...]) -> Path | None:
    """The excluded root `path` sits in, or None."""
    base = repo_root()
    for parts in excluded:
        root = base.joinpath(*parts)
        try:
            resolved = root.resolve()
        except OSError:  # pragma: no cover - resolving a plain join
            resolved = root
        if path == resolved or path.is_relative_to(resolved):
            return resolved
    return None


def _local_path(
    value: str,
    roots: tuple[Path, ...],
    excluded: tuple[tuple[str, ...], ...] = (),
) -> tuple[Path | None, dict | None]:
    """Resolve a caller-supplied LOCAL path and contain it to `roots`.

    The broker socket is reachable from the sandbox (same uid, socket in the
    bind mount), so without this a caller could read host files (`~/.ssh/...`)
    or write outside the repo as the host user. fs-perm (0600) gates other
    users, not the sandbox.

    `excluded` carves sub-trees back OUT of the permitted roots. A symlink
    aimed at one is caught too, because the check runs on the RESOLVED path.
    """
    root = roots[0]
    if "\0" in str(value):  # no file has one, and resolving it would raise
        return None, {
            "ok": False,
            "error": "remote_path_not_allowed",
            "output": "path holds a NUL byte",
        }
    path = Path(os.path.expanduser(str(value)))
    if not path.is_absolute():
        path = root / path
    # Resolved, then proven inside a permitted root before any filesystem use.
    # CodeQL does not model Path.is_relative_to as a guard.
    path = path.resolve()  # codeql[py/path-injection]
    if not _inside(path, roots):
        return None, {
            "ok": False,
            "error": "remote_path_not_allowed",
            "output": (
                f"path must resolve inside the repo or .sc-state/local: {value}"
            ),
        }
    forbidden = _excluded(path, excluded)
    if forbidden is not None:
        return None, {
            "ok": False,
            "error": "remote_path_not_allowed",
            "output": (
                f"path resolves inside {forbidden}, which push and pull never "
                f"read from or write into: {value}"
            ),
        }
    return path, None


def transfer_path(value: str, direction: str) -> tuple[Path | None, dict | None]:
    """Resolve one local push source or pull destination for ANY seat.

    The single place the transfer roots and their carved-out sub-trees are
    applied, used by `./sc vm` and `./sc remote` alike. `direction` is "push"
    (a local source) or "pull" (a local destination).
    """
    excluded = _PUSH_EXCLUDED if direction == "push" else _PULL_EXCLUDED
    return _local_path(str(value), _transfer_roots(), excluded)


def _guest_path(path: str) -> str:
    """A guest path in the only separator scp's SFTP mode reads correctly.

    Under `scp -s` the REMOTE side is an SFTP path, and the client treats a
    backslash as an ESCAPE character while glob-expanding a remote SOURCE. So
    `C:\\SubfloorTest\\plain.bin` reaches the server as `C:SubfloorTestplain.bin`
    and pulls fail with "No such file or directory", while the identical push
    (remote DESTINATION, not globbed) succeeds - exactly what the halo runs
    observed. Windows' sftp-server accepts forward slashes everywhere, drive
    letter included, so normalising here fixes pull without changing push.

    The caller's own spelling is what gets echoed back in the result; this is
    the wire form only.
    """
    return str(path).replace("\\", "/")


def _guest_spec(cfg: dict, path: str) -> str:
    """`user@host:<guest path>` for scp.

    Passed VERBATIM apart from the separator normalisation above - no shell
    quoting. `_scp_argv` forces the SFTP protocol, under which the remote path
    never reaches the guest's cmd.exe, so spaces and non-ASCII characters
    arrive byte-exact. Quoting here would put literal quote characters into
    the guest file name.

    The destination comes from `ssh_destination`, so the spec always begins
    with a valid user name: it cannot be read as an scp option, and a host or
    user holding `:` or `@` cannot move where the path starts.
    """
    destination = ssh_destination(cfg.get("ssh_user"), cfg.get("ssh_host"))
    return f"{destination}:{_guest_path(path)}"


def do_push(src: str, dest: str | None = None) -> dict:
    """Copy a local artifact INTO the guest over scp.

    `src` must resolve inside the repo or `.sc-state/local/`. `dest` is a guest
    path; it defaults to `<workspace>\\<basename(src)>`.
    """
    cfg = read() or {}
    if m := _missing(cfg, "ssh_host", "ssh_user", "ssh_key_path"):
        return {"ok": False, "output": m}
    if not str(src or "").strip():
        return {"ok": False, "output": "push: source is empty"}
    source, error = transfer_path(str(src), "push")
    if error:
        return error
    assert source is not None
    if not source.is_file():  # codeql[py/path-injection]
        return {"ok": False, "output": f"push: source not found: {source}"}
    target = str(dest).strip() if dest and str(dest).strip() else None
    if target is None:
        target = f"{_workspace(cfg)}\\{source.name}"
    if "\0" in target:
        return {"ok": False, "output": "push: destination holds a NUL byte"}
    size = source.stat().st_size  # codeql[py/path-injection]
    ok, output = _run(
        _scp_argv(cfg, str(source), _guest_spec(cfg, target)),
        timeout=TRANSFER_COMMAND_TIMEOUT,
    )
    if not ok:
        if unsupported := _scp_unsupported(output):
            return {**unsupported, "source": str(source), "destination": target}
        return {
            "ok": False,
            "error": "push_failed",
            "output": output or "scp to the guest failed",
            "source": str(source),
            "destination": target,
        }
    return {
        "ok": True,
        "output": f"copied {source.name} -> {target} ({size} bytes)",
        "source": str(source),
        "destination": target,
        "bytes": size,
    }


def do_pull(src: str, dest: str) -> dict:
    """Copy a guest file OUT over scp.

    `src` is a guest path; `dest` must resolve inside the repo or
    `.sc-state/local/`.
    """
    cfg = read() or {}
    if m := _missing(cfg, "ssh_host", "ssh_user", "ssh_key_path"):
        return {"ok": False, "output": m}
    if not str(src or "").strip():
        return {"ok": False, "output": "pull: guest source is empty"}
    if not str(dest or "").strip():
        return {"ok": False, "output": "pull: destination is empty"}
    if "\0" in str(src):
        return {"ok": False, "output": "pull: guest source holds a NUL byte"}
    destination, error = transfer_path(str(dest), "pull")
    if error:
        return error
    assert destination is not None
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)  # codeql[py/path-injection]
    except OSError as exc:
        return {"ok": False, "output": f"pull: destination unusable: {exc}"}
    ok, output = _run(
        _scp_argv(cfg, _guest_spec(cfg, str(src)), str(destination)),
        timeout=TRANSFER_COMMAND_TIMEOUT,
    )
    if not ok:
        if unsupported := _scp_unsupported(output):
            return {
                **unsupported,
                "source": str(src),
                "destination": str(destination),
            }
        return {
            "ok": False,
            "error": "pull_failed",
            "output": output or "scp from the guest failed",
            "source": str(src),
            "destination": str(destination),
        }
    try:
        size = destination.stat().st_size  # codeql[py/path-injection]
    except OSError:
        size = 0
    return {
        "ok": True,
        "output": f"copied {src} -> {destination} ({size} bytes)",
        "source": str(src),
        "destination": str(destination),
        "bytes": size,
    }


def do_capture(command: str | None = None) -> dict:
    """Collect installer/test state: optionally exec a command for its stdout,
    and always grab a `virsh screenshot` of the guest console (GUI installers
    show state on-screen, not on stdout). Screenshot returned base64."""
    cfg = read() or {}
    result: dict = {"ok": True}
    if command and str(command).strip():
        result["exec"] = do_exec(command)
        result["ok"] = bool(result["exec"].get("ok"))
    if m := _missing(cfg, "domain"):
        result["ok"] = False
        result["screenshot_error"] = m
        return result
    shot = Path(tempfile.gettempdir()) / f"sc_vm_{_domain(cfg)}.ppm"
    ok, out = _run(_virsh(cfg, "screenshot", _domain(cfg), str(shot)), timeout=30)
    if ok and shot.exists():
        data = shot.read_bytes()
        result["screenshot_b64"] = base64.b64encode(data).decode()
        result["screenshot_bytes"] = len(data)
        result["screenshot_format"] = next(
            (fmt for magic, fmt in CAPTURE_MAGIC if data.startswith(magic)),
            "ppm",
        )
        try:
            shot.unlink()
        except OSError:
            pass
    else:
        result["ok"] = False
        result["screenshot_error"] = out or "virsh screenshot produced no file"
    return result


# -- MCP tunnel (the GUI seam — broker-owned ssh forward, #263) ---------------
#
# Sandboxed seats cannot hold a live MCP session against the guest's Windows-MCP
# server: no ssh, no key, no route across libvirt NAT, and a host-loopback
# tunnel is invisible to the container. The seam: the broker (host-side, where
# the key lives) opens ONE `ssh -N -L` that forwards a UNIX SOCKET in the
# bind-mounted run/ dir straight to the guest's localhost-bound Windows-MCP
# port. OpenSSH does the byte plumbing — no HTTP proxying in the broker, so
# SSE/chunked streaming passes through untouched. In-sandbox, vm_mcp_relay.py
# bridges TCP→socket because `claude mcp add --transport http` only speaks TCP.

def _ssh_executable() -> str:
    return shutil.which("ssh") or "ssh"


def _tunnel_process() -> dict | None:
    return _owned_process(
        MCP_PIDFILE,
        kind="vm-mcp-tunnel",
        expected_executable=_ssh_executable(),
        required_token=str(MCP_SOCKET),
    )


def _tunnel_ready() -> bool:
    client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    client.settimeout(0.2)
    try:
        client.connect(str(MCP_SOCKET))
        return True
    except OSError:
        return False
    finally:
        client.close()


def _tunnel_pid() -> int | None:
    """The verified tunnel pid, or None for absent/legacy/recycled state."""
    state = _tunnel_process()
    return state["pid"] if state else None


def mcp_status() -> dict:
    state = _tunnel_process()
    pid = state["pid"] if state else None
    listening = _tunnel_ready()
    running = state is not None
    owns_listener = bool(
        state
        and listening
        and _process_owns_unix_listener(state["pid"], MCP_SOCKET)
    )
    return {"ok": True, "running": running, "pid": pid,
            "socket": str(MCP_SOCKET) if listening else None,
            "listening": listening,
            "unverified": listening and not owns_listener}


# 8000 was only ever the Windows-MCP default, and nothing is installed there
# now: every seat runs dos-win-mcp on 8765. Every adopted fork has 8000 saved,
# so a saved 8000 reads as 8765 rather than needing a hand edit. The cost: a
# guest whose server really listens on 8000 needs another port in its block.
_RETIRED_MCP_PORT = 8000


def _mcp_port(cfg: dict) -> int | None:
    """The guest port the tunnel forwards to: the block's `mcp_port` (default
    winbox.DEFAULT_MCP_PORT, 8765; a saved 8000 reads as 8765) as a port
    number, or None when it is not one. It becomes part of the `-L` argument,
    so it is never passed through unchecked."""
    port = port_number(cfg.get("mcp_port", winbox.DEFAULT_MCP_PORT))
    if port == _RETIRED_MCP_PORT:
        return winbox.DEFAULT_MCP_PORT
    return port


def port_number(value: object) -> int | None:
    """`value` as a port, 1 to 65535, or None. A whole number, or the same
    written as ASCII digits."""
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 5:
        value = int(value)
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        return None
    return value


def _tunnel_argv(cfg: dict, port: int) -> list[str]:
    """The `ssh -N -L` that forwards MCP_SOCKET to the guest's `port`.

    `_ssh_base_opts`, never a hand-rolled option list: it carries the key AND
    the pinned `known_hosts_path`. A tunnel that fell back to the operator's
    own ~/.ssh/known_hosts refused to open on a guest that had been reimaged
    since ("REMOTE HOST IDENTIFICATION HAS CHANGED"), while every other verb
    worked - they were reading the pin and this one was not.

    The destination is the last element and comes from `ssh_destination`, so
    it is a valid user and host and never an option (ArgvRefused otherwise).
    No command follows it.
    """
    destination = ssh_destination(cfg.get("ssh_user"), cfg.get("ssh_host"))
    return [
        "ssh", *_ssh_base_opts(cfg),
        "-p", str(_ssh_port(cfg)),
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ServerAliveInterval=30",
        "-o", "StreamLocalBindUnlink=yes",
        "-o", "StreamLocalBindMask=0177",
        "-N", "-L", f"{MCP_SOCKET}:127.0.0.1:{int(port)}",
        destination,
    ]


def do_mcp_up(wait: float = 15) -> dict:
    """Open the MCP tunnel. Idempotent — an already-live tunnel is reported, not
    doubled. The forward target is the SAVED block's `mcp_port` (default 8765,
    what provisioning installs dos-win-mcp on), never a caller-named port — same
    rule as every other verb: the sandbox names an action, not a destination."""
    cfg = read() or {}
    if m := _missing(cfg, "ssh_host", "ssh_user", "ssh_key_path"):
        return {"ok": False, "output": m}
    port = _mcp_port(cfg)
    if port is None:
        return {"ok": False, "output": "mcp_port must be 1..65535"}
    with _process_state_lock(MCP_LOCKFILE):
        state = _tunnel_process()
        ready = _tunnel_ready()
        if state and ready:
            if _process_record_matches(
                state,
                expected_executable=_ssh_executable(),
                required_token=str(MCP_SOCKET),
            ) and _process_owns_unix_listener(state["pid"], MCP_SOCKET):
                return {
                    "ok": True,
                    "running": True,
                    "listening": True,
                    "unverified": False,
                    "output": f"tunnel already up (pid {state['pid']})",
                    "socket": str(MCP_SOCKET),
                    "pid": state["pid"],
                    "port": int(state.get("port", port)),
                }
            return {
                "ok": False,
                "running": True,
                "unverified": True,
                "socket": str(MCP_SOCKET),
                "output": "tunnel socket is held by an unverified process; refusing to start",
            }
        if state is None and ready:
            return {
                "ok": False,
                "running": True,
                "unverified": True,
                "socket": str(MCP_SOCKET),
                "output": "tunnel socket is held by an unverified process; refusing to start",
            }
        if state and not _terminate_owned_process(
            state,
            expected_executable=_ssh_executable(),
            required_token=str(MCP_SOCKET),
        ):
            return {"ok": False, "output": "verified stale tunnel did not stop"}
        MCP_PIDFILE.unlink(missing_ok=True)
        MCP_SOCKET.unlink(missing_ok=True)

        argv = _tunnel_argv(cfg, port)
        RUN_DIR.mkdir(parents=True, exist_ok=True)
        try:
            with open(MCP_LOG, "wb") as log:
                p = subprocess.Popen(
                    argv,
                    stdin=subprocess.DEVNULL,
                    stdout=log,
                    stderr=log,
                    start_new_session=True,
                )
        except FileNotFoundError as e:
            return {
                "ok": False,
                "output": f"command not found: {e.filename} — is ssh installed on the host?",
            }
        state = _new_process_state(
            p.pid,
            kind="vm-mcp-tunnel",
            expected_executable=_ssh_executable(),
            required_token=str(MCP_SOCKET),
            port=port,
        )
        if state is None:
            return {
                "ok": False,
                "output": _unverified_process_error(
                    p,
                    label="ssh tunnel",
                    expected_executable=_ssh_executable(),
                    log_path=MCP_LOG,
                ),
            }
        _atomic_write_process_state(MCP_PIDFILE, state)
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            if p.poll() is not None:
                err = _bounded_log_tail(MCP_LOG)
                MCP_PIDFILE.unlink(missing_ok=True)
                MCP_SOCKET.unlink(missing_ok=True)
                return {
                    "ok": False,
                    "output": f"ssh tunnel exited (rc {p.returncode}): {err or '(no output)'}",
                }
            if _tunnel_ready():
                if not _process_record_matches(
                    state,
                    expected_executable=_ssh_executable(),
                    required_token=str(MCP_SOCKET),
                ):
                    error = _unverified_process_error(
                        p,
                        label="ssh tunnel",
                        expected_executable=_ssh_executable(),
                        log_path=MCP_LOG,
                    )
                    MCP_PIDFILE.unlink(missing_ok=True)
                    remaining = _tunnel_ready()
                    if not remaining:
                        MCP_SOCKET.unlink(missing_ok=True)
                    return {
                        "ok": False,
                        "running": remaining,
                        "unverified": remaining,
                        "socket": str(MCP_SOCKET) if remaining else None,
                        "output": (
                            f"{error}; tunnel socket remains live and unverified"
                            if remaining else error
                        ),
                    }
                if _process_owns_unix_listener(p.pid, MCP_SOCKET):
                    return {
                        "ok": True,
                        "running": True,
                        "listening": True,
                        "unverified": False,
                        "output": f"tunnel up — {MCP_SOCKET} -> guest 127.0.0.1:{port}",
                        "socket": str(MCP_SOCKET),
                        "pid": p.pid,
                        "port": port,
                    }
            time.sleep(0.2)
        stopped = _terminate_owned_process(
            state,
            expected_executable=_ssh_executable(),
            required_token=str(MCP_SOCKET),
        )
        err = _bounded_log_tail(MCP_LOG)
        if stopped:
            MCP_PIDFILE.unlink(missing_ok=True)
            MCP_SOCKET.unlink(missing_ok=True)
        detail = f": {err}" if err else ""
        return {
            "ok": False,
            "output": f"tunnel socket did not appear within {wait}s{detail}",
        }


def do_mcp_down() -> dict:
    """Close the MCP tunnel. Idempotent — safe to call with nothing running."""
    with _process_state_lock(MCP_LOCKFILE):
        state = _tunnel_process()
        stale = MCP_PIDFILE.exists() and state is None
        ready = _tunnel_ready()
        if state and not _terminate_owned_process(
            state,
            expected_executable=_ssh_executable(),
            required_token=str(MCP_SOCKET),
        ):
            return {
                "ok": False,
                "output": f"verified tunnel did not stop (pid {state['pid']})",
            }
        MCP_PIDFILE.unlink(missing_ok=True)
        if state is None and ready:
            return {
                "ok": False,
                "running": True,
                "unverified": True,
                "socket": str(MCP_SOCKET),
                "output": "unverified tunnel is still listening; state removed, process not signaled",
            }
        MCP_SOCKET.unlink(missing_ok=True)
        if state:
            output = f"tunnel stopped (pid {state['pid']})"
        elif stale:
            output = "tunnel not running (stale state removed)"
        else:
            output = "tunnel not running"
        return {"ok": True, "output": output}


# -- client: HTTP over the broker's unix socket ------------------------------


class BrokerConnectionError(ConnectionError):
    """The broker transport failed; request_sent marks uncertain mutations."""

    def __init__(self, message: str, *, request_sent: bool) -> None:
        super().__init__(message)
        self.request_sent = request_sent


class BrokerTimeoutError(BrokerConnectionError):
    """The broker transport exceeded its deadline."""


class BrokerResponseError(ConnectionError):
    """The broker returned an empty, partial, or malformed HTTP/JSON response."""

def broker_call(method: str, path: str, body: dict | None = None,
                timeout: int = 130) -> dict:
    """Speak HTTP/1.1 to the broker over its unix socket and return parsed JSON.
    Raises ConnectionError if the broker is not listening (so callers can render
    a 'start the broker' hint). Used by the in-sandbox server to proxy validate."""
    payload = b"" if body is None else json.dumps(body).encode()
    req = (
        f"{method} {path} HTTP/1.1\r\nHost: vm-broker\r\n"
        f"Content-Type: application/json\r\nContent-Length: {len(payload)}\r\n"
        f"Connection: close\r\n\r\n"
    ).encode() + payload
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
    chunks: list[bytes] = []
    request_sent = False
    try:
        s.connect(str(SOCKET))
        # Once send begins, a state-changing request may have reached the
        # broker even if the connection fails before sendall returns.
        request_sent = True
        s.sendall(req)
        while True:
            b = s.recv(65536)
            if not b:
                break
            chunks.append(b)
    except TimeoutError as e:
        raise BrokerTimeoutError(
            f"vm-broker timed out after {timeout}s",
            request_sent=request_sent,
        ) from e
    except (FileNotFoundError, ConnectionRefusedError, OSError) as e:
        raise BrokerConnectionError(
            f"vm-broker not reachable at {SOCKET}: {e}",
            request_sent=request_sent,
        ) from e
    finally:
        s.close()

    raw = b"".join(chunks)
    raw_head, separator, raw_body = raw.partition(b"\r\n\r\n")
    if not separator:
        raise BrokerResponseError("broker response did not contain HTTP headers")
    content_length: int | None = None
    for line in raw_head.split(b"\r\n")[1:]:
        name, colon, value = line.partition(b":")
        if colon and name.strip().lower() == b"content-length":
            try:
                content_length = int(value.strip())
            except ValueError as exc:
                raise BrokerResponseError("broker response had invalid Content-Length") from exc
    if content_length is not None and len(raw_body) != content_length:
        raise BrokerResponseError("broker response body was incomplete")
    if not raw_body:
        raise BrokerResponseError("broker response body was empty")
    try:
        decoded = json.loads(raw_body.decode())
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise BrokerResponseError("broker response was not valid JSON") from exc
    if not isinstance(decoded, dict):
        raise BrokerResponseError("broker response JSON was not an object")
    return decoded


NOT_LINKED_MESSAGE = (
    "no VM is linked on this install, so there is nothing for the broker to "
    "serve - link one with ./sc vm adopt --domain <domain> --ssh-user <user> "
    "(Windows guest) or ./sc vm init --domain ... (a guest you prepared)"
)
BROKER_DOWN_MESSAGE = (
    "a VM is linked but the VM broker is not running - start it on the host "
    "with ./sc vm-broker-up"
)


def broker_unreachable_error(operation: str) -> dict:
    """Name WHICH of the two cases a dead socket is.

    `./sc vm-broker-up` deliberately starts nothing when no `vm` or `remotes`
    block exists, so "start the broker" is the wrong fix for an unlinked
    install. The client reads the same instance.json the broker would, so it
    can tell the cases apart without the broker.
    """
    try:
        linked = bool(read())
    except Exception:  # an unreadable instance file is not "unlinked"
        linked = True
    if not linked:
        return operation_error(operation, "vm_not_linked", NOT_LINKED_MESSAGE, {})
    return operation_error(operation, "broker_unreachable", BROKER_DOWN_MESSAGE, {})


def _bounded(value: object) -> object:
    """Bound public error details and exclude accidental unbounded structures."""
    if isinstance(value, str):
        return value[:500]
    if isinstance(value, dict):
        return {str(key)[:80]: _bounded(item) for key, item in list(value.items())[:12]}
    if isinstance(value, list):
        return [_bounded(item) for item in value[:20]]
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return str(value)[:500]


def operation_success(operation: str, result: dict) -> dict:
    """Stable public success envelope shared by every model-facing VM client."""
    return {
        "schema_version": RESULT_SCHEMA_VERSION,
        "ok": True,
        "operation": operation,
        "result": result,
        "error": None,
    }


def operation_error(operation: str, code: str, message: str,
                    details: dict | None = None) -> dict:
    """Stable public error envelope with bounded, credential-free details."""
    return {
        "schema_version": RESULT_SCHEMA_VERSION,
        "ok": False,
        "operation": operation,
        "result": None,
        "error": {
            "code": code,
            "message": message[:500],
            "details": _bounded(details or {}),
        },
    }


class CaptureArtifactError(ValueError):
    """A safe, structured capture validation or materialization failure."""

    def __init__(self, code: str, message: str, details: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


def _capture_target(output: str | None, screenshot_format: str) -> Path:
    root = CAPTURE_ARTIFACT_ROOT.resolve()
    if output is None:
        target = root / f"capture-{time.time_ns()}.{screenshot_format}"
    else:
        target = Path(os.path.expanduser(output))
        if not target.is_absolute():
            target = ports.ENGINE.parent / target
    try:
        target = target.resolve(strict=False)
    except (OSError, RuntimeError, ValueError) as exc:
        raise CaptureArtifactError(
            "capture_output_invalid",
            "the capture output path is invalid",
            {"allowed_root": str(root)},
        ) from exc
    if target == root or not target.is_relative_to(root):
        raise CaptureArtifactError(
            "capture_output_not_allowed",
            "the capture output must stay inside the capture artifact area",
            {"allowed_root": str(root)},
        )
    return target


def _decode_capture(response: dict) -> tuple[bytes, str, str]:
    encoded = response.get("screenshot_b64")
    declared_bytes = response.get("screenshot_bytes")
    screenshot_format = response.get("screenshot_format")
    if (
        not isinstance(encoded, str)
        or isinstance(declared_bytes, bool)
        or not isinstance(declared_bytes, int)
        or not isinstance(screenshot_format, str)
    ):
        raise CaptureArtifactError(
            "capture_response_invalid",
            "the broker did not return complete capture metadata",
        )
    screenshot_format = screenshot_format.lower()
    mime_type = CAPTURE_MIME_TYPES.get(screenshot_format)
    if mime_type is None or declared_bytes <= 0:
        raise CaptureArtifactError(
            "capture_response_invalid",
            "the broker returned invalid capture metadata",
        )
    encoded_limit = 4 * ((MAX_CAPTURE_BYTES + 2) // 3)
    if declared_bytes > MAX_CAPTURE_BYTES or len(encoded) > encoded_limit:
        raise CaptureArtifactError(
            "capture_too_large",
            f"the capture exceeds the {MAX_CAPTURE_BYTES}-byte limit",
            {"max_bytes": MAX_CAPTURE_BYTES, "reported_bytes": declared_bytes},
        )
    try:
        data = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise CaptureArtifactError(
            "capture_response_invalid",
            "the broker returned invalid capture data",
        ) from exc
    if len(data) > MAX_CAPTURE_BYTES:
        raise CaptureArtifactError(
            "capture_too_large",
            f"the capture exceeds the {MAX_CAPTURE_BYTES}-byte limit",
            {"max_bytes": MAX_CAPTURE_BYTES, "reported_bytes": declared_bytes},
        )
    if len(data) != declared_bytes:
        raise CaptureArtifactError(
            "capture_response_invalid",
            "the capture byte count did not match the broker metadata",
            {"reported_bytes": declared_bytes, "decoded_bytes": len(data)},
        )
    return data, screenshot_format, mime_type


def _atomic_write_capture(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, raw_tmp = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=target.parent
    )
    tmp = Path(raw_tmp)
    try:
        os.fchmod(fd, 0o600)
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
    except Exception:
        if fd >= 0:
            os.close(fd)
        tmp.unlink(missing_ok=True)
        raise


def _materialize_capture(response: dict, output: str | None,
                         validated_target: Path | None) -> dict:
    try:
        data, screenshot_format, mime_type = _decode_capture(response)
        target = validated_target or _capture_target(output, screenshot_format)
        _atomic_write_capture(target, data)
    except CaptureArtifactError as exc:
        return operation_error("capture", exc.code, str(exc), exc.details)
    except OSError:
        return operation_error(
            "capture",
            "capture_write_failed",
            "the capture artifact could not be saved",
        )
    return operation_success("capture", {
        "path": str(target),
        "bytes": len(data),
        "format": screenshot_format,
        "mime_type": mime_type,
    })


def active_mcp_adapter() -> dict:
    """Describe the launched harness's declared Windows MCP capability."""
    harness = os.environ.get("SC_HARNESS")
    if not harness:
        return {
            "harness": None,
            "state": "unknown",
            "supported": False,
            "reason": (
                "SC_HARNESS is not set; this session predates the adapter "
                "identity contract — relaunch through the engine"
            ),
            "server_name": None,
        }
    path = ports.ENGINE / "adapters" / harness / "adapter.json"
    try:
        adapter = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return {
            "harness": harness,
            "state": "unknown",
            "supported": False,
            "reason": "the active harness adapter could not be read",
            "server_name": None,
        }
    streamable = (adapter.get("mcp") or {}).get("streamable_http") or {}
    supported = streamable.get("supported") is True
    managed = next((entry for entry in streamable.get("managed_servers", [])
                    if entry.get("name") == "windows-mcp"), {})
    return {
        "harness": harness,
        "state": "supported" if supported else "unsupported",
        "supported": supported,
        "reason": None if supported else str(
            streamable.get("reason") or "streamable HTTP MCP is unsupported"
        ),
        "server_name": managed.get("name") if supported else None,
    }


def _mcp_response_message(raw: bytes, content_type: str) -> dict | None:
    """Extract one bounded JSON-RPC response from JSON or SSE transport output."""
    candidates = [raw]
    if content_type.split(";", 1)[0].strip().lower() == "text/event-stream":
        candidates = [
            line.removeprefix(b"data:").strip()
            for line in raw.splitlines()
            if line.startswith(b"data:")
        ]
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except (UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(value, dict) and value.get("id") == 1:
            return value
    return None


def _close_mcp_probe_session(
    port: int,
    session_id: str,
    protocol: str,
    timeout: float,
) -> dict:
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        connection.request(
            "DELETE",
            MCP_ENDPOINT_PATH,
            headers={
                "Mcp-Session-Id": session_id,
                "MCP-Protocol-Version": protocol,
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        response.read(1024)
        status = int(response.status)
        confirmed = status in {200, 202, 204, 404, 405}
        return {
            "attempted": True,
            "confirmed": confirmed,
            "http_status": status,
            "error": None if confirmed else f"unexpected HTTP status {status}",
        }
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        return {
            "attempted": True,
            "confirmed": False,
            "http_status": None,
            "error": str(exc)[:500],
        }
    finally:
        connection.close()


def mcp_relay_port() -> int:
    """This fork's managed Windows-MCP relay port (instance.json ``vm_mcp_port``).

    Per instance, never a constant: host-runtime forks share one loopback (#1836).
    """
    return ports.ensure_vm_mcp_port()


def mcp_endpoint_status(
    port: int,
    *,
    timeout: float = MCP_ENDPOINT_PROBE_TIMEOUT,
) -> dict:
    """Verify the managed endpoint with a bounded MCP initialization handshake."""
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        payload = json.dumps({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {
                    "name": "super-coder-endpoint-probe",
                    "version": "1",
                },
            },
        }).encode()
        connection.request(
            "POST",
            MCP_ENDPOINT_PATH,
            body=payload,
            headers={
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
                "Connection": "close",
            },
        )
        response = connection.getresponse()
        raw = response.read(MCP_PROBE_LIMIT)
        status = int(response.status)
        message = _mcp_response_message(
            raw, str(response.getheader("Content-Type") or "")
        )
        result = message.get("result") if message else None
        protocol = result.get("protocolVersion") if isinstance(result, dict) else None
        ready = status == 200 and isinstance(protocol, str) and bool(protocol)
        session_id = response.getheader("Mcp-Session-Id")
        session_cleanup = {
            "attempted": False,
            "confirmed": True,
            "http_status": None,
            "error": None,
        }
        if ready and session_id:
            session_cleanup = _close_mcp_probe_session(
                port, session_id, protocol, timeout
            )
        if ready:
            error = None
        elif message and isinstance(message.get("error"), dict):
            error = str(message["error"].get("message") or "MCP initialization failed")
        elif status != 200:
            error = f"unexpected HTTP status {status}"
        else:
            error = "response did not contain an MCP initialization result"
        return {
            "url": f"http://127.0.0.1:{port}{MCP_ENDPOINT_PATH}",
            "ready": ready,
            "http_status": status,
            "error": None if ready else error[:500],
            "session_cleanup": session_cleanup,
        }
    except (OSError, TimeoutError, http.client.HTTPException) as exc:
        return {
            "url": f"http://127.0.0.1:{port}{MCP_ENDPOINT_PATH}",
            "ready": False,
            "http_status": None,
            "error": str(exc)[:500],
            "session_cleanup": {
                "attempted": False,
                "confirmed": False,
                "http_status": None,
                "error": "initialization did not complete",
            },
        }
    finally:
        connection.close()


def _relay_module():
    import vm_mcp_relay

    return vm_mcp_relay


def _public_tunnel(response: dict) -> dict:
    return {
        "running": bool(response.get("running")),
        "listening": bool(response.get("listening")),
        "unverified": bool(response.get("unverified")),
    }


def _public_relay(response: dict, port: int) -> dict:
    return {
        "running": bool(response.get("running")),
        "listening": bool(response.get("listening")),
        "unverified": bool(response.get("unverified")),
        "port": response.get("port", port),
    }


def wait_for_mcp_endpoint(
    port: int,
    *,
    timeout: float = MCP_ENDPOINT_WAIT_TIMEOUT,
    interval: float = MCP_ENDPOINT_WAIT_INTERVAL,
    clock=time.monotonic,
    sleep=time.sleep,
) -> dict:
    """Pace MCP initialize probes within one documented total wait budget."""
    deadline = clock() + timeout
    attempts = 0
    endpoint = None
    while True:
        remaining = deadline - clock()
        if endpoint is not None and remaining <= 0:
            return {
                **endpoint,
                "attempts": attempts,
                "timeout_seconds": timeout,
            }
        probe_timeout = max(
            0.05,
            min(MCP_ENDPOINT_PROBE_TIMEOUT, remaining),
        )
        endpoint = mcp_endpoint_status(port, timeout=probe_timeout)
        attempts += 1
        remaining = deadline - clock()
        if endpoint["ready"] or remaining <= 0:
            return {
                **endpoint,
                "attempts": attempts,
                "timeout_seconds": timeout,
            }
        sleep(min(interval, remaining))


def _mcp_snapshot(tunnel_response: dict) -> dict:
    port = mcp_relay_port()
    relay = _relay_module().status(port)
    tunnel = _public_tunnel(tunnel_response)
    public_relay = _public_relay(relay, port)
    endpoint = (
        mcp_endpoint_status(port)
        if tunnel["running"]
        and tunnel["listening"]
        and not tunnel["unverified"]
        and public_relay["running"]
        and public_relay["listening"]
        and not public_relay["unverified"]
        else {
            "url": f"http://127.0.0.1:{port}{MCP_ENDPOINT_PATH}",
            "ready": False,
            "http_status": None,
            "error": "tunnel and relay are not both verified",
            "session_cleanup": {
                "attempted": False,
                "confirmed": False,
                "http_status": None,
                "error": "initialization did not complete",
            },
        }
    )
    return {
        "adapter": active_mcp_adapter(),
        "tunnel": tunnel,
        "relay": public_relay,
        "endpoint": endpoint,
    }


def _mcp_broker_call(method: str, path: str) -> tuple[dict | None, dict | None]:
    try:
        return (
            broker_call(method, path, None, timeout=DEFAULT_CLIENT_TIMEOUT),
            None,
        )
    except BrokerTimeoutError:
        return None, operation_error(
            "mcp", "mcp_timeout", "the MCP broker operation timed out"
        )
    except BrokerConnectionError:
        return None, broker_unreachable_error("mcp")
    except BrokerResponseError:
        return None, operation_error(
            "mcp", "broker_response_invalid",
            "the VM broker did not return a complete response",
        )


def _rollback_mcp_tunnel() -> dict:
    response, error = _mcp_broker_call("POST", "/mcp/down")
    if error:
        return {
            "ok": False,
            "uncertain": True,
            "result": None,
            "error": _bounded(error["error"]),
        }
    return {
        "ok": bool(response and response.get("ok")),
        "uncertain": not bool(response),
        "result": _bounded(response or {}),
        "error": None,
    }


def run_mcp_operation(action: str) -> dict:
    """Inspect or control the complete managed Windows MCP transport."""
    operation = f"mcp_{action}"
    if action not in {"status", "up", "down"}:
        return operation_error(
            operation, "operation_unknown", "unknown MCP operation"
        )

    adapter = active_mcp_adapter()
    if action == "up" and not adapter["supported"]:
        details = {
            "harness": adapter["harness"],
            "adapter_state": adapter["state"],
        }
        if adapter["state"] == "unknown" and adapter["harness"] is None:
            details["recovery"] = "relaunch_through_engine"
        return operation_error(
            operation,
            "mcp_adapter_unsupported",
            adapter["reason"] or "the active harness does not support Windows MCP",
            details,
        )

    if action == "status":
        tunnel_response, error = _mcp_broker_call("GET", "/mcp/status")
        if error:
            error["operation"] = operation
            return error
        if not tunnel_response or not tunnel_response.get("ok"):
            return _broker_failure(operation, tunnel_response or {})
        return operation_success(operation, _mcp_snapshot(tunnel_response))

    relay_module = _relay_module()
    port = mcp_relay_port()
    if action == "up":
        tunnel_response, error = _mcp_broker_call("POST", "/mcp/up")
        if error:
            error["operation"] = operation
            return error
        if not tunnel_response or not tunnel_response.get("ok"):
            return _broker_failure(operation, tunnel_response or {})

        relay_response = relay_module.up(port)
        if not relay_response.get("ok"):
            tunnel_cleanup = _rollback_mcp_tunnel()
            return operation_error(
                operation,
                "mcp_relay_failed",
                str(relay_response.get("output") or "the MCP relay did not start"),
                {
                    "relay": _public_relay(relay_response, port),
                    "tunnel_cleanup": tunnel_cleanup,
                },
            )

        endpoint = wait_for_mcp_endpoint(port)
        if not endpoint["ready"]:
            relay_cleanup = relay_module.down(port)
            tunnel_cleanup = _rollback_mcp_tunnel()
            return operation_error(
                operation,
                "mcp_endpoint_unavailable",
                "the managed Windows MCP endpoint did not answer a verification probe",
                {
                    "endpoint": endpoint,
                    "relay_cleanup": relay_cleanup,
                    "tunnel_cleanup": tunnel_cleanup,
                },
            )

        return operation_success(operation, {
            "adapter": adapter,
            "tunnel": _public_tunnel(tunnel_response),
            "relay": _public_relay(relay_response, port),
            "endpoint": endpoint,
        })

    relay_response = relay_module.down(port)
    tunnel_response, error = _mcp_broker_call("POST", "/mcp/down")
    if error:
        error["operation"] = operation
        error["error"]["details"] = {
            "relay_cleanup": _bounded(relay_response),
        }
        return error
    if not relay_response.get("ok") or not (tunnel_response or {}).get("ok"):
        return operation_error(
            operation,
            "mcp_down_incomplete",
            "the MCP relay and tunnel did not both confirm shutdown",
            {
                "relay_cleanup": relay_response,
                "tunnel_cleanup": tunnel_response or {},
            },
        )
    return operation_success(operation, {
        "adapter": adapter,
        "relay_cleanup": relay_response,
        "tunnel_cleanup": tunnel_response,
        "endpoint": {
            "url": f"http://127.0.0.1:{port}{MCP_ENDPOINT_PATH}",
            "ready": False,
            "http_status": None,
            "error": "transport stopped",
        },
    })


def _broker_failure(operation: str, response: dict) -> dict:
    if response.get("error") == "vm_leased":
        return operation_error(
            operation,
            "vm_leased",
            str(response.get("output") or "another fork holds the VM lease"),
            {"holder": response.get("holder")},
        )
    if response.get("error") == "vm_busy":
        return operation_error(
            operation,
            "vm_busy",
            str(response.get("output") or "another VM mutation is still running"),
            {"wait_seconds": response.get("wait_seconds")},
        )
    if operation == "reset" and response.get("reset_outcome") == "unknown":
        return operation_error(
            operation,
            "reset_result_unknown",
            str(
                response.get("output")
                or "the snapshot reset could not be confirmed"
            ),
            {"domain_state": response.get("domain_state", "unknown")},
        )
    if operation == "exec":
        exit_code = response.get("exit")
        stderr = response.get("stderr")
        error_code = response.get("error")
        if error_code not in {
            "exec_validation_failed",
            "exec_unavailable",
            "exec_timeout",
        }:
            error_code = "exec_failed"
        return operation_error(
            operation,
            error_code,
            (
                stderr
                if isinstance(stderr, str) and stderr
                else "the exec operation failed"
            ),
            {
                "exit_code": (
                    exit_code
                    if isinstance(exit_code, int) and not isinstance(exit_code, bool)
                    else -1
                ),
            },
        )
    details: dict = {}
    for key in ("domain_state", "attempts", "last_readiness_error"):
        if key in response:
            details[key] = response[key]
    return operation_error(
        operation,
        (
            str(response["error"])
            if isinstance(response.get("error"), str)
            else f"{operation}_failed"
        ),
        str(
            response.get("output")
            or response.get("screenshot_error")
            or response.get("error")
            or f"{operation} failed"
        ),
        details,
    )


def client_transfer_body(operation: str, src: str | None, dest: str | None,
                         *, remote: bool = False) -> tuple[dict, dict | None]:
    """Anchor only the local operand. The host broker still checks containment."""
    body = {"src": src, "dest": dest}
    local = "src" if operation == "push" else "dest"
    for key, field in (("src", "source"), ("dest", "destination")):
        value = body[key]
        if key == "dest" and operation == "push" and not remote and value is None:
            continue  # The guest workspace default is broker-owned.
        if remote:
            code = "remote_push_invalid" if operation == "push" else "remote_pull_invalid"
        elif operation == "push":
            code = "push_source_invalid" if key == "src" else "push_destination_invalid"
        else:
            code = "pull_source_invalid" if key == "src" else "pull_destination_invalid"
        if not isinstance(value, str) or not value.strip():
            return {}, operation_error(operation, code, f"the {operation} {field} is empty")
        if "\0" in value:
            return {}, operation_error(
                operation, code, f"the {operation} {field} holds a NUL byte"
            )
        if key == local:
            try:
                body[key] = str(project_root.invocation_path(value))
            except (OSError, RuntimeError, ValueError):
                return {}, operation_error(
                    operation, code, f"the {operation} {field} is invalid"
                )
    return body, None


def run_operation(operation: str, *, command: str | None = None,
                  src: str | None = None, dest: str | None = None,
                  output: str | None = None, force: bool = False,
                  snapshot: str | None = None, running: bool = False) -> dict:
    """Call one core broker operation once and normalize its public result."""
    validated_target: Path | None = None
    if operation == "exec" and (not isinstance(command, str) or not command.strip()):
        return operation_error(
            operation, "exec_command_invalid", "the guest command is empty"
        )
    transfer = None
    if operation in {"push", "pull"}:
        transfer, error = client_transfer_body(operation, src, dest)
        if error:
            return error
    if operation == "capture" and output is not None:
        try:
            validated_target = _capture_target(output, "ppm")
        except CaptureArtifactError as exc:
            return operation_error(operation, exc.code, str(exc), exc.details)
    calls = {
        "status": ("GET", "/status", None, DEFAULT_CLIENT_TIMEOUT),
        "start": ("POST", "/start", None, START_CLIENT_TIMEOUT),
        "stop": ("POST", "/stop", {"force": force}, STOP_CLIENT_TIMEOUT),
        "restart": ("POST", "/restart", None, RESTART_CLIENT_TIMEOUT),
        "snapshot_list": (
            "GET", "/snapshot/list", None, DEFAULT_CLIENT_TIMEOUT
        ),
        "snapshot_create": (
            "POST", "/snapshot/create", {"name": snapshot},
            SNAPSHOT_COMMAND_TIMEOUT + MUTATION_LOCK_TIMEOUT + 15,
        ),
        "snapshot_delete": (
            "POST", "/snapshot/delete", {"name": snapshot},
            SNAPSHOT_COMMAND_TIMEOUT + MUTATION_LOCK_TIMEOUT + 15,
        ),
        "reset": (
            "POST", "/reset",
            {"running": bool(running),
             **({"snapshot": snapshot} if snapshot else {})},
            RESET_CLIENT_TIMEOUT,
        ),
        "bake": (
            "POST", "/bake", {**({"name": snapshot} if snapshot else {})},
            BAKE_CLIENT_TIMEOUT,
        ),
        "exec": ("POST", "/exec", {"command": command}, EXEC_CLIENT_TIMEOUT),
        "push": ("POST", "/push", transfer, TRANSFER_CLIENT_TIMEOUT),
        "pull": ("POST", "/pull", transfer, TRANSFER_CLIENT_TIMEOUT),
        "capture": ("POST", "/capture", {}, CAPTURE_CLIENT_TIMEOUT),
    }
    if operation not in calls:
        return operation_error(operation, "operation_unknown", "unknown VM operation")
    method, path, body, timeout = calls[operation]
    try:
        response = broker_call(method, path, body, timeout=timeout)
    except BrokerTimeoutError as exc:
        if operation == "reset" and exc.request_sent:
            return operation_error(
                operation,
                "reset_result_unknown",
                "the broker connection closed before reset could be confirmed",
                {"domain_state": "unknown"},
            )
        if operation == "reset":
            return broker_unreachable_error(operation)
        return operation_error(
            operation,
            f"{operation}_timeout",
            f"the VM {operation} operation timed out after {timeout}s",
            {"timeout_seconds": timeout},
        )
    except BrokerConnectionError as exc:
        if operation == "reset" and exc.request_sent:
            return operation_error(
                operation,
                "reset_result_unknown",
                "the broker connection closed before reset could be confirmed",
                {"domain_state": "unknown"},
            )
        return broker_unreachable_error(operation)
    except BrokerResponseError:
        if operation == "reset":
            return operation_error(
                operation,
                "reset_result_unknown",
                "the broker connection closed before reset could be confirmed",
                {"domain_state": "unknown"},
            )
        return operation_error(
            operation,
            "broker_response_invalid",
            "the VM broker did not return a complete response",
            {},
        )

    if response.get("error") in {"vm_busy", "vm_leased"}:
        return _broker_failure(operation, response)
    if operation == "exec" and response.get("ran") is True:
        exit_code = response.get("exit")
        stdout = response.get("stdout")
        stderr = response.get("stderr")
        if (
            isinstance(exit_code, bool)
            or not isinstance(exit_code, int)
            or not isinstance(stdout, str)
            or not isinstance(stderr, str)
        ):
            return operation_error(
                operation,
                "broker_response_invalid",
                "the VM broker did not return a complete response",
            )
        return operation_success(
            operation,
            {"exit_code": exit_code, "stdout": stdout, "stderr": stderr},
        )
    if not response.get("ok"):
        return _broker_failure(operation, response)
    try:
        if operation == "status":
            mcp = _mcp_snapshot({
                "running": response["mcp_tunnel_running"],
                "listening": response.get(
                    "mcp_tunnel_listening",
                    response["mcp_tunnel_running"]
                    or response.get("mcp_tunnel_unverified", False),
                ),
                "unverified": response.get("mcp_tunnel_unverified", False),
            })
            return operation_success(operation, {
                "broker": {"ready": True},
                "domain": {
                    "name": response["domain"],
                    "state": response["domain_state"],
                },
                "ssh": {
                    "ready": bool(response["ssh_ready"]),
                    "last_error": response.get("ssh_error"),
                },
                "mcp": {
                    "tunnel_running": mcp["tunnel"]["running"],
                    "tunnel_listening": mcp["tunnel"]["listening"],
                    "unverified": mcp["tunnel"]["unverified"],
                },
                "relay": mcp["relay"],
                "endpoint": mcp["endpoint"],
                "adapter": mcp["adapter"],
            })
        if operation == "start":
            return operation_success(operation, {
                "domain": {
                    "name": response["domain"],
                    "state": response["domain_state"],
                },
                "started": bool(response["started"]),
                "ssh": {
                    "ready": True,
                    "attempts": int(response["attempts"]),
                    "last_error": None,
                },
            })
        if operation == "stop":
            return operation_success(operation, {
                "domain": {
                    "name": response["domain"],
                    "state": response["domain_state"],
                },
                "stopped": bool(response["stopped"]),
                "forced": bool(response["forced"]),
            })
        if operation == "restart":
            return operation_success(operation, {
                "domain": {
                    "name": response["domain"],
                    "state": response["domain_state"],
                },
                "restarted": bool(response["restarted"]),
                "ssh": {
                    "ready": True,
                    "attempts": int(response["attempts"]),
                    "last_error": None,
                },
            })
        if operation == "snapshot_list":
            snapshots = response["snapshots"]
            if not isinstance(snapshots, list):
                raise TypeError
            skipped = response.get("skipped") or []
            if not isinstance(skipped, list):
                raise TypeError
            return operation_success(operation, {
                "domain": response["domain"],
                "snapshots": snapshots,
                **({"skipped": skipped} if skipped else {}),
            })
        if operation in {"snapshot_create", "snapshot_delete"}:
            return operation_success(operation, {
                "domain": response["domain"],
                "snapshot": response["snapshot"],
            })
        if operation in {"push", "pull"}:
            source = response["source"]
            destination = response["destination"]
            transferred = response["bytes"]
            if (
                not isinstance(source, str)
                or not isinstance(destination, str)
                or isinstance(transferred, bool)
                or not isinstance(transferred, int)
            ):
                raise TypeError
            return operation_success(operation, {
                "source": source,
                "destination": destination,
                "bytes": transferred,
            })
        if operation == "bake":
            return operation_success(operation, {
                "domain": {
                    "name": response["domain"],
                    "state": response["domain_state"],
                },
                "snapshot": response["snapshot"],
                "baseline_updated": bool(response["baseline_updated"]),
            })
        if operation == "capture":
            return _materialize_capture(response, output, validated_target)
        return operation_success(operation, {
            "domain": {
                "name": response["domain"],
                "state": response["domain_state"],
            },
            "snapshot": response["snapshot"],
        })
    except (KeyError, TypeError, ValueError):
        if operation == "reset":
            return operation_error(
                operation,
                "reset_result_unknown",
                "the broker connection closed before reset could be confirmed",
                {"domain_state": "unknown"},
            )
        return operation_error(
            operation,
            "broker_response_invalid",
            "the VM broker did not return the required result fields",
            {},
        )


def run_init(config: dict) -> dict:
    """Persist only the vm block, then report broker health without requiring it.

    The write is confirmed by reading it back (see `write_block_and_confirm`):
    a block that does not round-trip is an `init_write_failed`, not a success
    that strands `bake` and the broker on an unreadable instance file.
    """
    try:
        write_block_and_confirm(config)
    except BlockWriteError as exc:
        return operation_error("init", "init_write_failed", str(exc))
    broker_ready = False
    try:
        health = broker_call("GET", "/health", None, timeout=5)
        broker_ready = health.get("ok") is True
    except (BrokerConnectionError, BrokerTimeoutError, BrokerResponseError):
        pass
    return operation_success("init", {
        "vm": config,
        "broker": {
            "ready": broker_ready,
            "start_command": "./sc vm-broker-up",
        },
    })


# -- link-time verification (shared by `vm init` and `remote add`) -----------
#
# A link command that only writes a block reports "saved" for a domain that
# does not exist or a key the guest refuses. These run the same validators the
# GUI wizard uses, at link time, and say what to run next for each failure.

BROKER_START_WAIT = 20
BROKER_START_INTERVAL = 1
BROKER_START_TIMEOUT = 120
LINK_CHECK_TIMEOUT = 150
LINK_NEXT = {
    "domain": (
        "list the host's domains with `virsh list --all` (pass --libvirt-uri "
        "when it is not the default connection), then re-run ./sc vm init "
        "--domain <name>"
    ),
    "ssh": (
        "make sure the guest is running and that --ssh-host, --ssh-user and "
        "--ssh-key-path are right, then re-run ./sc vm init; a Windows guest "
        "is prepared end to end by ./sc vm adopt"
    ),
    "snapshot": (
        "name a snapshot that exists (./sc vm snapshot list) with ./sc vm "
        "init --snapshot <name>, or take it with ./sc vm bake <name>"
    ),
    "toolchain": (
        "provision the guest (./sc vm adopt, or install over ./sc vm exec), "
        "then keep it with ./sc vm bake"
    ),
}


def _broker_ready() -> bool:
    try:
        return broker_call("GET", "/health", None, timeout=5).get("ok") is True
    except (BrokerConnectionError, BrokerTimeoutError, BrokerResponseError):
        return False


def _dispatch_broker_up() -> tuple[bool, str]:
    """Run `./sc vm-broker-up` the way adoption does: one fixed dispatcher verb.

    Kept as its own seam so tests replace it - it starts a real host process.
    """
    dispatch = ports.ENGINE / "scripts" / "dispatch.sh"
    root = repo_root()
    try:
        process = subprocess.run(
            ["sh", str(dispatch), "vm-broker-up"], capture_output=True,
            text=True, cwd=str(root), timeout=BROKER_START_TIMEOUT, check=False,
            env={**os.environ, "SC_CALLER_ROOT": str(root)},
            encoding="utf-8", errors="replace",
        )
    except FileNotFoundError as exc:
        return False, f"command not found: {exc.filename}"
    except subprocess.TimeoutExpired:
        return False, f"vm-broker-up: timed out (>{BROKER_START_TIMEOUT}s)"
    return process.returncode == 0, (process.stdout + process.stderr).strip()


def ensure_broker() -> dict:
    """Make sure the broker serves the block that was just saved.

    Already answering -> nothing to do. On the host -> start it exactly as
    `./sc vm adopt` does and wait for the socket. In a sandbox the broker
    cannot be started from here, so the exact host command is returned
    instead of a guess.
    """
    state = {"ready": False, "started": False, "start_command": "./sc vm-broker-up"}
    if _broker_ready():
        return {**state, "ready": True}
    if os.environ.get("SC_SANDBOX"):
        return {
            **state,
            "detail": "the broker runs on the host; run ./sc vm-broker-up there",
        }
    ok, output = _dispatch_broker_up()
    if not ok:
        return {**state, "detail": output[:300] or "./sc vm-broker-up failed"}
    deadline = time.monotonic() + BROKER_START_WAIT
    while True:
        if _broker_ready():
            return {**state, "ready": True, "started": True}
        if time.monotonic() >= deadline:
            break
        time.sleep(BROKER_START_INTERVAL)
    return {
        **state,
        "detail": (
            f"the broker did not answer within {BROKER_START_WAIT}s of "
            "./sc vm-broker-up - read .super-coder/run/vm-broker.log"
        ),
    }


def _link_check(check: str, config: dict) -> dict | None:
    """One validator result, or None when it could not be run at all.

    The validators need `virsh` and the key, which only the host has; a
    sandboxed caller asks the broker to run them against the candidate block.
    """
    if not os.environ.get("SC_SANDBOX"):
        return validate(check, config)
    try:
        response = broker_call(
            "POST", f"/validate/{check}", {"vm": config},
            timeout=LINK_CHECK_TIMEOUT,
        )
    except (BrokerConnectionError, BrokerTimeoutError, BrokerResponseError):
        return None
    return response if isinstance(response.get("ok"), bool) else None


POWERED_OFF_NEXT = (
    "./sc vm start, then re-run ./sc vm init - or pass --no-verify to link "
    "the guest while it is off"
)


def _link_power_state(config: dict) -> str | None:
    """The domain's power state, or None when it cannot be read.

    `./sc vm bake` leaves a seat powered off, so a re-link of a healthy seat
    meets a guest that cannot answer SSH. That is a different fact from a
    wrong host, user or key and must not be reported as one.
    """
    if os.environ.get("SC_SANDBOX"):
        try:
            response = broker_call(
                "GET", "/status", None, timeout=DEFAULT_CLIENT_TIMEOUT
            )
        except (BrokerConnectionError, BrokerTimeoutError, BrokerResponseError):
            return None
        state = response.get("domain_state")
        return state if isinstance(state, str) else None
    ok, state = _domain_state(config)
    return state if ok else None


def verify_link(config: dict) -> dict:
    """Run every setup check against `config`; pass/fail and a next step each.

    A powered-off guest is reported as that (`powered_off` on the ssh and
    toolchain entries, `guest_powered_off` on the report): the checks that
    need a running guest are not run, rather than run and blamed on the link.
    """
    checks: list[dict] = []
    ssh_ok = True
    powered_off = False
    for check in CHECKS:
        if check == "ssh" and checks and checks[0]["ok"]:
            powered_off = _link_power_state(config) == "powered_off"
        if check in ("ssh", "toolchain") and powered_off:
            checks.append({
                "check": check, "ok": False, "skipped": True,
                "powered_off": True,
                "output": "not run: the guest is powered off, so this was "
                          "not tested (the link itself may be fine)",
                "next": POWERED_OFF_NEXT if check == "ssh" else None,
            })
            continue
        if check == "toolchain" and not ssh_ok:
            checks.append({
                "check": check, "ok": False, "skipped": True,
                "output": "not run: it needs the ssh check to pass first",
                "next": None,
            })
            continue
        result = _link_check(check, config)
        if result is None:
            entry = {
                "check": check, "ok": False, "skipped": True,
                "output": "not run: the VM broker is not reachable from here",
                "next": "./sc vm-broker-up on the host, then re-run ./sc vm init",
            }
        else:
            ok = bool(result["ok"])
            entry = {
                "check": check, "ok": ok, "skipped": False,
                "output": str(result.get("output") or "")[:300],
                "next": None if ok else LINK_NEXT[check],
            }
        if check == "ssh":
            ssh_ok = entry["ok"]
        checks.append(entry)
    return {
        "passed": all(item["ok"] for item in checks),
        "checks": checks,
        "guest_powered_off": powered_off,
    }


def link_lines(checks: list, broker: dict | None) -> list[str]:
    """Human lines for a link report: one per check, then the broker state."""
    lines = []
    for item in checks or []:
        if not isinstance(item, dict):
            continue
        mark = "✓" if item.get("ok") else ("-" if item.get("skipped") else "✗")
        detail = str(item.get("output") or "").strip().splitlines()
        lines.append(
            f"  {mark} {item.get('check')}"
            + (f": {detail[0][:160]}" if detail and not item.get("ok") else "")
        )
        if item.get("next"):
            lines.append(f"      next: {item['next']}")
    if isinstance(broker, dict):
        if broker.get("ready"):
            lines.append(
                "  broker started" if broker.get("started") else "  broker ready"
            )
        else:
            lines.append(
                f"  broker not running; start: {broker.get('start_command')}"
                + (f" ({broker['detail']})" if broker.get("detail") else "")
            )
    return lines


def verify_init(config: dict) -> dict:
    """The verifying half of `./sc vm init`, run after the block is saved.

    The block is ALREADY durable when this runs: a failed check reports
    `init_verify_failed` and says so, rather than discarding a block the
    operator may be fixing one field at a time. `--no-verify` skips this.
    """
    broker = ensure_broker()
    verify = verify_link(config)
    if verify["passed"]:
        return operation_success(
            "init", {"vm": config, "broker": broker, "verify": verify}
        )
    failed = [item["check"] for item in verify["checks"] if not item["ok"]]
    if all(item["ok"] or item.get("powered_off") for item in verify["checks"]):
        # Not a wrong link: everything that can be tested with the guest off
        # passed. Still non-zero, because SSH was not proven.
        return operation_error(
            "init", "init_guest_powered_off",
            "the vm block IS saved and the checks that do not need a running "
            "guest passed, but the guest is powered off, so SSH was not "
            "tested. This is not a wrong link. Run ./sc vm start and re-run "
            "./sc vm init, or pass --no-verify to link it while it is off.",
            {"saved": True, "guest_powered_off": True,
             "checks": verify["checks"], "broker": broker},
        )
    return operation_error(
        "init", "init_verify_failed",
        "the vm block IS saved, but the link did not verify ("
        + ", ".join(failed) + "). Fix what the checks name and re-run "
        "./sc vm init, or pass --no-verify to save without testing.",
        {"saved": True, "checks": verify["checks"], "broker": broker},
    )


def run_lease(action: str, task: str | None = None, minutes: int | None = None,
              note: str | None = None) -> dict:
    """Read, claim or release the host-wide lease this fork shares with others."""
    operation = f"lease_{action}"
    calls = {
        "status": ("GET", "/lease", None),
        "take": ("POST", "/lease/take",
                 {"task": task or "sc vm lease take",
                  **({"minutes": minutes} if minutes else {})}),
        "give": ("POST", "/lease/give", {"note": note or ""}),
    }
    method, path, body = calls[action]
    try:
        response = broker_call(method, path, body, timeout=DEFAULT_CLIENT_TIMEOUT)
    except (BrokerConnectionError, BrokerResponseError):
        return broker_unreachable_error(operation)
    if not response.get("ok"):
        if response.get("error") == "vm_not_linked":
            return broker_unreachable_error(operation)
        return _broker_failure(operation, response)
    return operation_success(operation, {
        "domain": response.get("domain"),
        "owner": response.get("owner"),
        "lease": response.get("lease"),
    })


def _human_result(value: dict) -> str:
    if not value["ok"]:
        error = value["error"]
        head = f"✗ {value['operation']} [{error['code']}]: {error['message']}"
        details = error.get("details") or {}
        if error["code"] in ("init_verify_failed", "init_guest_powered_off"):
            return "\n".join(
                [head, *link_lines(details.get("checks"), details.get("broker"))]
            )
        return head
    operation = value["operation"]
    result = value["result"]
    if operation.startswith("lease_"):
        lease = result["lease"]
        if not lease or lease.get("expired"):
            return f"{result['domain']} is free (this fork: {result['owner']})"
        mine = " (this fork)" if lease["owner"] == result["owner"] else ""
        return (
            f"{result['domain']} held by {lease['owner']}{mine}: {lease['task']}"
            f" · since {lease['since']} · until {lease['expires']}"
        )
    if operation == "status":
        ssh = "ready" if result["ssh"]["ready"] else "not ready"
        mcp = (
            "MCP tunnel unverified"
            if result["mcp"]["unverified"]
            else (
                "MCP tunnel running"
                if result["mcp"]["tunnel_running"]
                else "MCP tunnel not running"
            )
        )
        relay = (
            "relay unverified"
            if result["relay"]["unverified"]
            else ("relay running" if result["relay"]["running"] else "relay stopped")
        )
        endpoint = (
            "endpoint ready" if result["endpoint"]["ready"] else "endpoint unavailable"
        )
        adapter = result["adapter"]
        adapter_text = (
            f"{adapter['harness']} adapter supported"
            if adapter["supported"]
            else f"{adapter['harness'] or 'unknown'} adapter {adapter['state']}"
        )
        return (
            f"VM {result['domain']['state']} · SSH {ssh} · broker ready · "
            f"{mcp} · {relay} · {endpoint} · {adapter_text}"
        )
    if operation == "mcp_status":
        tunnel = result["tunnel"]
        relay = result["relay"]
        return (
            f"MCP tunnel {'unverified' if tunnel['unverified'] else ('running' if tunnel['running'] else 'stopped')} · "
            f"relay {'unverified' if relay['unverified'] else ('running' if relay['running'] else 'stopped')} · "
            f"endpoint {'ready' if result['endpoint']['ready'] else 'unavailable'} · "
            f"adapter {result['adapter']['state']}"
        )
    if operation == "mcp_up":
        return (
            f"Windows MCP ready at {result['endpoint']['url']} · "
            f"adapter {result['adapter']['harness']}"
        )
    if operation == "mcp_down":
        return "Windows MCP relay stopped · tunnel stopped"
    if operation == "start":
        action = "started" if result["started"] else "already running"
        return f"VM {action} · SSH ready after {result['ssh']['attempts']} attempt(s)"
    if operation == "init":
        if "verify" in result:
            return "\n".join([
                "VM configuration saved · link verified",
                *link_lines(result["verify"]["checks"], result["broker"]),
            ])
        if result["broker"]["ready"]:
            return "VM configuration saved (not verified) · broker ready"
        return (
            "VM configuration saved (not verified) · broker not running; "
            "start: ./sc vm-broker-up"
        )
    if operation == "stop":
        action = "force-stopped" if result["forced"] else (
            "stopped" if result["stopped"] else "already powered off"
        )
        return f"VM {action}"
    if operation == "restart":
        return f"VM restarted · SSH ready after {result['ssh']['attempts']} attempt(s)"
    if operation == "snapshot_list":
        lines = [
            f"{'*' if item['current'] else ' '} {item['name']}"
            f" · {item.get('creation_time') or 'creation time unavailable'}"
            for item in result["snapshots"]
        ] or ["No VM snapshots"]
        if result.get("skipped"):
            lines.append(
                "skipped (name begins with '-'): "
                + ", ".join(str(name) for name in result["skipped"])
            )
        return "\n".join(lines)
    if operation == "snapshot_create":
        return f"Created VM snapshot '{result['snapshot']}'"
    if operation == "snapshot_delete":
        return f"Deleted VM snapshot '{result['snapshot']}'"
    if operation == "exec":
        lines = [f"Guest command exited {result['exit_code']}"]
        if result["stdout"]:
            lines.append(f"stdout:\n{result['stdout'].rstrip()}")
        if result["stderr"]:
            lines.append(f"stderr:\n{result['stderr'].rstrip()}")
        return "\n".join(lines)
    if operation == "push":
        return (
            f"Pushed {result['source']} -> {result['destination']} "
            f"({result['bytes']} bytes)"
        )
    if operation == "pull":
        return (
            f"Pulled {result['source']} -> {result['destination']} "
            f"({result['bytes']} bytes)"
        )
    if operation == "bake":
        baseline = (
            " · vm block baseline updated" if result["baseline_updated"] else ""
        )
        return (
            f"Baked VM snapshot '{result['snapshot']}' offline · "
            f"{result['domain']['state']}{baseline}"
        )
    if operation == "capture":
        return (
            f"Capture saved to {result['path']} "
            f"({result['bytes']} bytes, {result['mime_type']})"
        )
    return f"VM reset to '{result['snapshot']}' · {result['domain']['state']}"


def client_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="./sc vm",
        description="Observe and control the configured Windows test VM.",
    )
    commands = parser.add_subparsers(dest="operation", required=True)
    adopt = commands.add_parser(
        "adopt",
        help="adopt a booted Windows guest: key, harden, provision, verify, baseline",
        description=(
            "Host-only two-command adoption (spec #232). Phases: locate, wait, "
            "install_key, harden, provision, verify, write_block, broker, "
            "baseline — each reported done, skipped or failed. Every phase is "
            "idempotent, so re-running after a toolchain change skips what is "
            "already satisfied. JSON result fields: domain; phases[].name, "
            "phases[].status, phases[].detail; vm (the block written); "
            "next_steps."
        ),
    )
    adopt.add_argument("--domain", required=True, help="libvirt domain name")
    adopt.add_argument(
        "--ssh-user",
        help="guest administrator account; defaults to the saved vm block's ssh_user",
    )
    adopt.add_argument(
        "--ssh-host", help="guest address when DHCP and ARP cannot resolve it"
    )
    adopt.add_argument(
        "--snapshot", default="baseline", help="baseline snapshot name (default baseline)"
    )
    adopt.add_argument(
        "--libvirt-uri", default="qemu:///system", help="default qemu:///system"
    )
    adopt.add_argument(
        "--password-file",
        help="read the guest password from this file instead of the TTY",
    )
    adopt.add_argument(
        "--bootstrap-url", help="override the bootstrap.ps1 URL printed for the guest"
    )
    adopt.add_argument(
        "--no-provision", action="store_true",
        help="skip provisioning and the declared checks; adopt the guest as it is",
    )
    adopt.add_argument(
        "--wait", type=int, default=900,
        help="seconds to wait for the guest's TCP 22 (default 900)",
    )
    adopt.add_argument("--json", action="store_true", help="print one JSON result object")
    init = commands.add_parser(
        "init",
        help="write the vm block from explicit flags, start the broker and "
             "test the link (domain, ssh, snapshot, declared checks)"
    )
    init.add_argument("--domain")
    init.add_argument("--snapshot")
    # retired-compat (spec #232): the guest share is gone. The flag is still
    # PARSED so an operator's old note does not hard-fail; the value is dropped
    # and never written to the vm block. Hidden from help. This is the one
    # surface that may still spell the retired field name.
    init.add_argument("--transfer-dir", help=argparse.SUPPRESS)  # retired-compat (spec #232)
    init.add_argument("--ssh-host")
    init.add_argument("--ssh-user")
    init.add_argument("--ssh-key-path")
    init.add_argument("--libvirt-uri")
    init.add_argument("--ssh-port", type=int)
    init.add_argument("--mcp-port", type=int)
    init.add_argument(
        "--workspace", help="guest working directory, e.g. C:\\SubfloorTest"
    )
    init.add_argument(
        "--known-hosts-path",
        help="host-side known_hosts file pinning the guest host key",
    )
    init.add_argument(
        "--no-verify", action="store_true",
        help="save the block without testing the link or starting the broker "
             "(offline setup)",
    )
    init.add_argument("--json", action="store_true", help="print one JSON result object")
    status = commands.add_parser(
        "status",
        help="observe VM readiness without mutation",
        description=(
            "Read-only status. JSON result fields: broker.ready; domain.name, "
            "domain.state; ssh.ready, ssh.last_error; mcp.tunnel_running, "
            "mcp.tunnel_listening, mcp.unverified; relay.running, "
            "relay.listening, relay.unverified; endpoint.ready, "
            "endpoint.http_status; adapter.state, adapter.supported."
        ),
    )
    status.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    start = commands.add_parser(
        "start",
        help="start only when off and wait for SSH",
        description=(
            "Non-resetting start. JSON result fields: domain.name, domain.state; "
            "started; ssh.ready, ssh.attempts, ssh.last_error."
        ),
    )
    start.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    stop = commands.add_parser(
        "stop", help="power off the VM; --force permits virsh destroy"
    )
    stop.add_argument("--force", action="store_true")
    stop.add_argument("--json", action="store_true", help="print one JSON result object")
    restart = commands.add_parser(
        "restart", help="gracefully stop, start, and wait for SSH"
    )
    restart.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    lease = commands.add_parser(
        "lease",
        help="share the VM with other forks: status, take, give",
        description=(
            "Forks that share one VM domain share one host-wide lease. Verbs "
            "that change the guest claim it automatically and extend it; take "
            "a longer lease for a manual or MCP session, and give it back when "
            "done. stop and reset --off release it."
        ),
    )
    lease_commands = lease.add_subparsers(dest="lease_action", required=True)
    lease_status = lease_commands.add_parser("status", help="who holds the VM")
    lease_take = lease_commands.add_parser(
        "take", help="claim or extend the lease for this fork"
    )
    lease_take.add_argument("task", help="what this fork is doing, in a few words")
    lease_take.add_argument(
        "--for", dest="minutes", type=int, default=None,
        help="minutes to hold it (default 120, at most 480)",
    )
    lease_give = lease_commands.add_parser("give", help="release this fork's lease")
    lease_give.add_argument("--note", help="what is left on the guest, if anything")
    for command_parser in (lease_status, lease_take, lease_give):
        command_parser.add_argument(
            "--json", action="store_true", help="print one JSON result object"
        )
    snapshot = commands.add_parser("snapshot", help="list, create, or delete snapshots")
    snapshot_commands = snapshot.add_subparsers(dest="snapshot_action", required=True)
    snapshot_list = snapshot_commands.add_parser("list", help="list snapshots")
    snapshot_list.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    for action in ("create", "delete"):
        command_parser = snapshot_commands.add_parser(
            action, help=f"{action} a snapshot"
        )
        command_parser.add_argument("name")
        command_parser.add_argument(
            "--json", action="store_true", help="print one JSON result object"
        )
    reset = commands.add_parser(
        "reset",
        help="restore a snapshot, leaving the VM off or running",
        description=(
            "Snapshot reset. Exactly one of --off or --running is required. "
            "JSON result fields: domain.name, domain.state; snapshot."
        ),
    )
    reset_state = reset.add_mutually_exclusive_group(required=True)
    reset_state.add_argument(
        "--off",
        action="store_true",
        help="leave the restored VM powered off (bounded graceful stop)",
    )
    reset_state.add_argument(
        "--running",
        action="store_true",
        help="leave the restored VM running",
    )
    reset.add_argument("snapshot", nargs="?", help="snapshot name; defaults to configured")
    reset.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    push = commands.add_parser(
        "push",
        help="copy a permitted local file into the guest over scp",
        description=(
            "Copy a file from this repo or .sc-state/local into the guest over "
            "scp. DEST is a guest path and defaults to "
            "<workspace>\\<basename>. JSON result fields: source, "
            "destination, bytes."
        ),
    )
    push.add_argument("src", help="source file inside the repo or .sc-state/local")
    push.add_argument("dest", nargs="?", help="optional guest destination path")
    push.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    pull = commands.add_parser(
        "pull",
        help="copy a guest file back into the repo over scp",
        description=(
            "Copy a file out of the guest over scp. DEST must resolve inside "
            "this repo or .sc-state/local. JSON result fields: source, "
            "destination, bytes."
        ),
    )
    pull.add_argument("src", help="guest source path")
    pull.add_argument("dest", help="local destination inside the repo or .sc-state/local")
    pull.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    bake = commands.add_parser(
        "bake",
        help="graceful shutdown, then replace the baseline snapshot offline",
        description=(
            "Re-bake the baseline: graceful shutdown, replace (never stack) the "
            "snapshot offline, and leave the guest powered off. NAME redefines "
            "the baseline and updates the vm block's snapshot. JSON result "
            "fields: domain.name, domain.state; snapshot; baseline_updated."
        ),
    )
    bake.add_argument(
        "name", nargs="?", help="snapshot name; defaults to the configured baseline"
    )
    bake.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    execute = commands.add_parser(
        "exec",
        help="execute one exact guest command",
        description=(
            "Execute arguments after -- or the exact UTF-8 contents of one "
            "--command-file. Commands run through SSH under the guest default "
            "shell, cmd.exe; invoke PowerShell explicitly. Guest console stdout "
            "is decoded lossily; base64-encode output guest-side when byte-exact "
            "output is required. JSON result fields: exit_code, stdout, stderr."
        ),
    )
    execute.add_argument(
        "--command-file",
        help="read the exact guest command from this UTF-8 file",
    )
    execute.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    execute.add_argument(
        "command", nargs=argparse.REMAINDER, metavar="COMMAND",
        help="guest command arguments following --",
    )
    capture = commands.add_parser(
        "capture",
        help="save a bounded screenshot as a local artifact",
        description=(
            "Atomically save a mode-0600 screenshot under "
            ".sc-state/local/vm-captures by default. An explicit --output must "
            "stay under .sc-state/local/vm-captures. JSON result fields: path, "
            "bytes, format, mime_type."
        ),
    )
    capture.add_argument(
        "--output", help="artifact path under .sc-state/local/vm-captures"
    )
    capture.add_argument(
        "--json", action="store_true", help="print one JSON result object"
    )
    mcp = commands.add_parser(
        "mcp",
        help="inspect or control the managed Windows MCP transport",
        description=(
            "Manage the adapter-declared Windows MCP endpoint without starting "
            "or resetting the VM. status is read-only; up verifies tunnel, "
            "relay, and HTTP endpoint; down reports relay and tunnel cleanup "
            "separately."
        ),
    )
    mcp_commands = mcp.add_subparsers(dest="mcp_action", required=True)
    for action, help_text, description in (
        (
            "status",
            "inspect adapter, tunnel, relay, and endpoint",
            "Read-only MCP status. JSON result fields: adapter.harness, "
            "adapter.state, adapter.supported, adapter.reason, "
            "adapter.server_name; tunnel.running, tunnel.listening, "
            "tunnel.unverified; relay.running, relay.listening, "
            "relay.unverified, relay.port; endpoint.url, endpoint.ready, "
            "endpoint.http_status, endpoint.error, "
            "endpoint.session_cleanup.attempted, "
            "endpoint.session_cleanup.confirmed, "
            "endpoint.session_cleanup.http_status, "
            "endpoint.session_cleanup.error.",
        ),
        (
            "up",
            f"start tunnel and relay, then pace endpoint probes for up to "
            f"{MCP_ENDPOINT_WAIT_TIMEOUT:g}s",
            f"Start tunnel and relay, then pace endpoint probes for up to "
            f"{MCP_ENDPOINT_WAIT_TIMEOUT:g}s. JSON result fields: "
            "adapter.harness, "
            "adapter.state, adapter.supported, adapter.reason, "
            "adapter.server_name; tunnel.running, tunnel.listening, "
            "tunnel.unverified; relay.running, relay.listening, "
            "relay.unverified, relay.port; endpoint.url, endpoint.ready, "
            "endpoint.http_status, endpoint.error, endpoint.attempts, "
            "endpoint.timeout_seconds, endpoint.session_cleanup.attempted, "
            "endpoint.session_cleanup.confirmed, "
            "endpoint.session_cleanup.http_status, "
            "endpoint.session_cleanup.error.",
        ),
        (
            "down",
            "stop verified relay and tunnel instances",
            "Verified MCP shutdown. JSON result fields: adapter.harness, "
            "adapter.state, adapter.supported, adapter.reason, "
            "adapter.server_name; relay_cleanup.ok, relay_cleanup.output; "
            "tunnel_cleanup.ok, tunnel_cleanup.output; endpoint.url, "
            "endpoint.ready, endpoint.http_status, endpoint.error.",
        ),
    ):
        command_parser = mcp_commands.add_parser(
            action,
            help=help_text,
            description=description,
        )
        command_parser.add_argument(
            "--json", action="store_true", help="print one JSON result object"
        )
    args = parser.parse_args(argv)
    if args.operation == "adopt":
        # Deferred import: vm_adopt imports THIS module for its ssh/virsh
        # primitives, so binding it at import time would be circular.
        import vm_adopt

        value = vm_adopt.run_adopt(
            domain=args.domain,
            ssh_user=args.ssh_user,
            ssh_host=args.ssh_host,
            snapshot=args.snapshot,
            libvirt_uri=args.libvirt_uri,
            password_file=args.password_file,
            bootstrap_url=args.bootstrap_url,
            provision=not args.no_provision,
            wait=args.wait,
        )
        if args.json:
            print(json.dumps(value, separators=(",", ":")))
        else:
            print(
                vm_adopt.human_report(value),
                file=sys.stdout if value["ok"] else sys.stderr,
            )
        return 0 if value["ok"] else 1
    if args.operation == "init":
        config = dict(read() or {})
        for key, candidate in (
            ("domain", args.domain),
            ("snapshot", args.snapshot),
            ("ssh_host", args.ssh_host),
            ("ssh_user", args.ssh_user),
            ("ssh_key_path", args.ssh_key_path),
            ("libvirt_uri", args.libvirt_uri),
            ("ssh_port", args.ssh_port),
            ("mcp_port", args.mcp_port),
            ("workspace", args.workspace),
            ("known_hosts_path", args.known_hosts_path),
        ):
            if candidate is not None:
                config[key] = candidate
        # The guest share is retired (spec #232). Old operator notes still pass
        # --transfer-dir, so accept it, drop it, and say so instead of failing.
        config.pop("transfer_dir", None)  # retired-compat (spec #232)
        config.setdefault("ssh_port", 22)
        config.setdefault("mcp_port", winbox.DEFAULT_MCP_PORT)
        config.setdefault("workspace", winbox.DEFAULT_WORKSPACE)
        missing = _missing(
            config,
            "domain",
            "snapshot",
            "ssh_host",
            "ssh_user",
            "ssh_key_path",
        )
        if missing:
            value = operation_error("init", "init_config_invalid", missing)
        elif not _valid_resource_name(config["snapshot"]):
            value = operation_error(
                "init",
                "init_config_invalid",
                "snapshot name must match [a-z0-9][a-z0-9-]{0,31}",
            )
        elif any(
            isinstance(config[field], bool)
            or not isinstance(config[field], int)
            or not 1 <= config[field] <= 65535
            for field in ("ssh_port", "mcp_port")
        ):
            value = operation_error(
                "init", "init_config_invalid", "ssh_port and mcp_port must be 1..65535"
            )
        else:
            value = run_init(config)
            if value["ok"] and not args.no_verify:
                value = verify_init(config)
            if args.transfer_dir is not None and not args.json:  # retired-compat (spec #232)
                print(
                    "note: --transfer-dir is retired and was ignored — the "  # retired-compat (spec #232)
                    "guest share is gone; push/pull now run over scp.",
                    file=sys.stderr,
                )
    elif args.operation == "mcp":
        value = run_mcp_operation(args.mcp_action)
    elif args.operation == "stop":
        value = run_operation("stop", force=args.force)
    elif args.operation == "lease":
        value = run_lease(
            args.lease_action,
            task=getattr(args, "task", None),
            minutes=getattr(args, "minutes", None),
            note=getattr(args, "note", None),
        )
    elif args.operation == "snapshot":
        value = run_operation(
            f"snapshot_{args.snapshot_action}",
            snapshot=getattr(args, "name", None),
        )
    elif args.operation == "reset":
        value = run_operation(
            "reset", snapshot=args.snapshot, running=bool(args.running)
        )
    elif args.operation == "bake":
        value = run_operation("bake", snapshot=args.name)
    elif args.operation == "exec":
        command_parts = args.command
        if command_parts[:1] == ["--"]:
            command_parts = command_parts[1:]
        if args.command_file and command_parts:
            value = operation_error(
                "exec",
                "exec_arguments_invalid",
                "use either arguments after -- or --command-file, not both",
            )
        elif args.command_file:
            try:
                command_text = project_root.invocation_path(
                    args.command_file).read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                value = operation_error(
                    "exec",
                    "exec_command_file_invalid",
                    "the command file could not be read as UTF-8",
                )
            else:
                value = run_operation("exec", command=command_text)
        else:
            value = run_operation("exec", command=" ".join(command_parts))
    elif args.operation == "push":
        value = run_operation("push", src=args.src, dest=args.dest)
    elif args.operation == "pull":
        value = run_operation("pull", src=args.src, dest=args.dest)
    elif args.operation == "capture":
        value = run_operation("capture", output=args.output)
    else:
        value = run_operation(args.operation)
    if args.json:
        print(json.dumps(value, separators=(",", ":")))
    else:
        print(_human_result(value), file=sys.stdout if value["ok"] else sys.stderr)
    return 0 if value["ok"] else 1


# -- host CLI (path lookup for `sc`; verbs for manual no-broker testing) ------

def main(argv: list[str]) -> int:
    mode = argv[0] if argv else "sock"
    if mode == "client":
        return client_main(argv[1:])
    if mode == "sock":
        print(SOCKET)
    elif mode == "configured":
        # One broker serves both the configured VM and named remotes.
        return 0 if read() or ports.resolve(persist=False).get("remotes") else 1
    elif mode == "exec":
        print(json.dumps(do_exec(" ".join(argv[1:]))))
    elif mode == "reset":
        # `vm.py reset` boots clean; `vm.py reset off` lands clean + powered off
        print(json.dumps(do_reset(running=(argv[1:2] != ["off"]))))
    elif mode == "push":
        print(json.dumps(do_push(argv[1] if len(argv) > 1 else "",
                                 argv[2] if len(argv) > 2 else None)))
    elif mode == "pull":
        print(json.dumps(do_pull(argv[1] if len(argv) > 1 else "",
                                 argv[2] if len(argv) > 2 else "")))
    elif mode == "capture":
        print(json.dumps(do_capture(" ".join(argv[1:]) or None)))
    elif mode == "bake":
        # `./sc vm-bake` — the HOST-DIRECT bake. Same operation as the `bake`
        # client verb, but reached in this process instead of through the
        # broker, so it still works when the broker is down. The client verb
        # is the shell-legal route and the one to use normally.
        r = do_bake(argv[1] if len(argv) > 1 else None)
        print(json.dumps(r))
        return 0 if r["ok"] else 1
    elif mode == "mcp-sock":
        print(MCP_SOCKET)
    elif mode == "mcp-up":
        r = do_mcp_up()
        print(json.dumps(r))
        return 0 if r["ok"] else 1
    elif mode == "mcp-down":
        print(json.dumps(do_mcp_down()))
    elif mode == "mcp-status":
        print(json.dumps(mcp_status()))
    elif mode == "validate":
        print(json.dumps(validate(argv[1] if len(argv) > 1 else "", read() or {})))
    else:
        sys.exit("usage: vm.py [client <adopt|status|start|push|pull|exec|capture|bake|"
                 "reset --off|--running>|sock|exec <cmd>|reset|bake [name]|"
                 "push <src> [dest]|pull <src> <dest>|capture [cmd]"
                 "|mcp-sock|mcp-up|mcp-down|mcp-status|validate <check>]")
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
