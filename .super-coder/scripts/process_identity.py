"""Native process identity shared by terminal sessions and durable jobs.

The existing start_ticks fields carry Linux start ticks or a Darwin process
start timestamp in microseconds. They survive exec and fit existing records.
Job records also bind the identity to a boot session.
"""
from __future__ import annotations

import ctypes as c
import errno
import os
import signal
import struct
import sys
import time
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

DARWIN = sys.platform == "darwin"
PROC = Path("/proc")

# Darwin layouts from XNU's sys/proc_info.h and sys/proc_info_private.h.
_PROC_ALL_PIDS = 1
_PROC_GROUP_PIDS = 2
_PID_BSD_INFO = 3
_PID_VNODE_PATH_INFO = 9
_PID_BSD_WITH_UNIQUE_ID = 18
_BSD = struct.Struct("=12I16s32s5IiQQ")
_UNIQUE_ID = struct.Struct("=16sQQi20x")
_VNODE_INFO_SIZE = 152
_MAX_PATH = 1024
_SZOMB = 5
_PROC_FLAG_CONTROLT = 0x80
_KERN_PROCARGS2 = (1, 49)


class Process(NamedTuple):
    start_ticks: int
    ppid: int
    group: int
    zombie: bool
    comm: str
    tty: int
    pid_version: int | None = None


@lru_cache
def _libproc():
    lib = c.CDLL("/usr/lib/libproc.dylib", use_errno=True)
    lib.proc_pidinfo.argtypes = [c.c_int, c.c_int, c.c_uint64, c.c_void_p, c.c_int]
    lib.proc_listpids.argtypes = [c.c_uint32, c.c_uint32, c.c_void_p, c.c_int]
    return lib


@lru_cache
def _libsystem():
    lib = c.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
    lib.sysctlbyname.argtypes = [
        c.c_char_p, c.c_void_p, c.POINTER(c.c_size_t), c.c_void_p, c.c_size_t,
    ]
    lib.sysctl.argtypes = [
        c.POINTER(c.c_int), c.c_uint, c.c_void_p,
        c.POINTER(c.c_size_t), c.c_void_p, c.c_size_t,
    ]
    return lib


def _os_error():
    code = c.get_errno() or errno.EIO
    return OSError(code, os.strerror(code))


def _pidinfo(pid: int, flavor: int, size: int) -> bytes:
    buffer = c.create_string_buffer(size)
    c.set_errno(0)
    count = _libproc().proc_pidinfo(pid, flavor, 0, buffer, size)
    if count != size:
        raise _os_error()
    return buffer.raw


def _darwin_process(pid: int, *, signal_identity: bool = False) -> Process:
    size = _BSD.size + (_UNIQUE_ID.size if signal_identity else 0)
    flavor = _PID_BSD_WITH_UNIQUE_ID if signal_identity else _PID_BSD_INFO
    data = _pidinfo(pid, flavor, size)
    fields = _BSD.unpack_from(data)
    flags, status, _, actual_pid, parent = fields[:5]
    if actual_pid != pid:
        raise OSError(errno.EIO, "process probe returned a different PID")
    comm, _, _, group, _, tty, _, _, seconds, microseconds = fields[12:]
    pid_version = _UNIQUE_ID.unpack_from(data, _BSD.size)[3] if signal_identity else None
    return Process(seconds * 1_000_000 + microseconds, parent, group,
                   status == _SZOMB, os.fsdecode(comm.split(b"\0", 1)[0]),
                   tty if flags & _PROC_FLAG_CONTROLT else 0, pid_version)


def read(pid: int) -> Process:
    if pid <= 0:
        raise ProcessLookupError(errno.ESRCH, "invalid PID")
    if DARWIN:
        return _darwin_process(pid)
    name, _, tail = (PROC / str(pid) / "stat").read_text().rpartition(")")
    fields = tail.split()
    return Process(int(fields[19]), int(fields[1]), int(fields[2]), fields[0] == "Z",
                   name.partition("(")[2], int(fields[4]))


def start_ticks(pid: int) -> int | None:
    try:
        process = read(pid)
    except (OSError, ValueError, IndexError):
        return None
    return None if process.zombie else process.start_ticks


def pids(*, group: int | None = None) -> list[int]:
    if not DARWIN:
        return [int(entry.name) for entry in PROC.iterdir() if entry.name.isdecimal()]
    selector, argument = (_PROC_GROUP_PIDS, group) if group is not None else (_PROC_ALL_PIDS, 0)
    query = _libproc().proc_listpids
    size = query(selector, argument, None, 0)
    if size <= 0:
        raise _os_error()
    while True:
        # Allow for processes created between sizing and enumeration.
        entries = (c.c_int * (size // c.sizeof(c.c_int) + 32))()
        capacity = c.sizeof(entries)
        c.set_errno(0)
        total = query(selector, argument, entries, capacity)
        if total < 0 or (total == 0 and c.get_errno()):
            raise _os_error()
        if total < capacity:
            return [pid for pid in entries[:total // c.sizeof(c.c_int)] if pid > 0]
        size = capacity * 2


def cwd(pid: int) -> str:
    if not DARWIN:
        return os.readlink(PROC / str(pid) / "cwd")
    size = 2 * (_VNODE_INFO_SIZE + _MAX_PATH)
    raw = _pidinfo(pid, _PID_VNODE_PATH_INFO, size)
    path = raw[_VNODE_INFO_SIZE:_VNODE_INFO_SIZE + _MAX_PATH].split(b"\0", 1)[0]
    if not path:
        raise OSError(errno.ENOENT, "process working directory unavailable")
    return os.fsdecode(path)


def _darwin_procargs(pid: int) -> bytes:
    # KERN_PROCARGS2 returns argc, executable path/padding, argv, then env.
    mib = (c.c_int * 3)(*_KERN_PROCARGS2, pid)
    query = _libsystem().sysctl
    size = c.c_size_t()
    if query(mib, len(mib), None, c.byref(size), None, 0) < 0:
        raise _os_error()
    buffer = c.create_string_buffer(size.value)
    if query(mib, len(mib), buffer, c.byref(size), None, 0) < 0:
        raise _os_error()
    raw = buffer.raw[:size.value]
    if len(raw) < 4:
        raise OSError(errno.EIO, "process arguments unavailable")
    return raw


def darwin_launch_name(pid: int) -> str:
    """Name used to invoke the executable, including a versioned binary's symlink."""
    raw = _darwin_procargs(pid)
    launch_path = raw[4:].split(b"\0", 1)[0]
    return os.fsdecode(os.path.basename(launch_path))


def _darwin_args_and_env(pid: int) -> tuple[list[bytes], list[bytes]]:
    raw = _darwin_procargs(pid)
    argc = struct.unpack_from("=i", raw)[0]
    _, _, args_and_env = raw[4:].partition(b"\0")
    parts = args_and_env.lstrip(b"\0").split(b"\0")
    if not 0 < argc < len(parts):
        raise OSError(errno.EIO, "invalid process argument data")
    return parts[:argc], parts[argc:]


def cmdline(pid: int) -> list[str]:
    if DARWIN:
        args, _ = _darwin_args_and_env(pid)
    else:
        raw = (PROC / str(pid) / "cmdline").read_bytes()
        args = raw.removesuffix(b"\0").split(b"\0") if raw else []
    return [os.fsdecode(arg) for arg in args]


def environ_has(pid: int, marker: bytes) -> bool:
    if not DARWIN:
        return marker in (PROC / str(pid) / "environ").read_bytes().split(b"\0")
    _, env = _darwin_args_and_env(pid)
    return marker in env


def boot_id() -> str:
    if not DARWIN:
        return (PROC / "sys/kernel/random/boot_id").read_text().strip()
    data = c.create_string_buffer(64)
    size = c.c_size_t(len(data))
    if _libsystem().sysctlbyname(b"kern.bootsessionuuid", data, c.byref(size), None, 0) < 0:
        raise _os_error()
    return data.value.decode("ascii")


def signal_darwin(pid: int, ticks: int, sig: int) -> bool:
    """Signal a matching incarnation using the kernel's PID-version check.

    An exec can change the PID version between the probe and the signal.
    The kernel refuses that stale token, so re-read the identity on ESRCH.
    """
    if pid <= 1 or pid == os.getpid():
        return False
    send = getattr(_libproc(), "proc_signal_with_audittoken", None)
    if send is None:
        raise OSError(errno.ENOSYS, "identity-bound process signalling unavailable")
    send.argtypes = [c.c_void_p, c.c_int]
    for _ in range(2):
        try:
            process = _darwin_process(pid, signal_identity=True)
        except (FileNotFoundError, ProcessLookupError):
            return False
        if process.zombie or process.start_ticks != ticks:
            return False
        if process.pid_version is None:
            raise OSError(errno.EIO, "Darwin process version unavailable")
        token = (c.c_uint32 * 8)()
        token[5], token[7] = pid, process.pid_version
        c.set_errno(0)
        if send(token, sig) == 0:
            return True
        if c.get_errno() != errno.ESRCH:
            raise _os_error()
    return False


def terminate_darwin(identities: list[tuple[int, int]], *,
                     term_grace: float, kill_grace: float) -> list[int]:
    """Stop confirmed processes and members of the groups they lead."""
    targets: dict[int, int] = {}

    def enroll() -> None:
        for leader, ticks in identities:
            try:
                process = read(leader)
            except (FileNotFoundError, ProcessLookupError):
                continue
            if process.start_ticks != ticks or leader <= 1:
                continue
            targets[leader] = ticks
            if process.group != leader or leader == os.getpgrp():
                continue
            members = {}
            for pid in pids(group=leader):
                try:
                    member = read(pid)
                except (FileNotFoundError, ProcessLookupError):
                    continue
                if member.group == leader and member.start_ticks >= ticks:
                    members[pid] = member.start_ticks
            if start_ticks(leader) == ticks:
                targets.update(members)

    def wait(grace: float) -> list[int]:
        deadline = time.monotonic() + grace
        while True:
            pending = [pid for pid, ticks in targets.items() if start_ticks(pid) == ticks]
            remaining = deadline - time.monotonic()
            if not pending or remaining <= 0:
                return pending
            time.sleep(min(remaining, 0.05))

    enroll()
    for pid, ticks in targets.items():
        signal_darwin(pid, ticks, signal.SIGTERM)
    if wait(term_grace):
        enroll()
        for pid, ticks in targets.items():
            signal_darwin(pid, ticks, signal.SIGKILL)
    return wait(kill_grace)
