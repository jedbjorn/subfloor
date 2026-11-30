"""Fixed, unprivileged operations on a Lima lease's Unix endpoints."""
from __future__ import annotations

import re
import subprocess

from darwin_lima import SSH, Lima
from state_relocation import RelocationError

VM_ROOT = "/dev/shm"
VM_PREFIX = "subfloor-broker-"
LEASE_ID = re.compile(r"[0-9a-f]{32}")
VM_NAME = re.compile(r"subfloor-broker-[0-9a-f]{32}-[a-z0-9_]{8}")
BROKERS = ("ts", "pm2", "db")

# OpenSSH passes the remote argv through the login shell. Only literal flags
# and locally validated ASCII tokens enter it; the program goes over stdin.
REMOTE = r"""
import json
import os
import pathlib
import re
import stat
import subprocess
import sys
import tempfile

operation, uid, token, *args = sys.argv[1:]
uid = int(uid)
root = pathlib.Path("/dev/shm")
if (os.geteuid() != uid or not re.fullmatch(r"[0-9a-f]{32}", token)
        or subprocess.check_output(["/usr/bin/stat", "-f", "-c", "%T", str(root)]).strip() != b"tmpfs"):
    sys.exit("Lima endpoint requires the enrolled UID and guest-local tmpfs")
boot = pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()
prefix = f"subfloor-broker-{token}-"
if operation == "acquire":
    directory = pathlib.Path(tempfile.mkdtemp(prefix=prefix, dir=root))
    print(json.dumps([directory.name, directory.stat().st_ino, boot]))
    sys.exit(0)

name, inode, epoch, *services = args
if (not re.fullmatch(re.escape(prefix) + r"[a-z0-9_]{8}", name)
        or not set(services) <= {"ts", "pm2", "db"}):
    sys.exit("invalid Lima endpoint identity")
directory = root / name
try:
    info = directory.lstat()
except FileNotFoundError:
    if operation == "release":
        sys.exit(0)
    raise
if (boot != epoch or info.st_dev != root.stat().st_dev or info.st_ino != int(inode)
        or info.st_uid != uid or not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700):
    sys.exit("Lima endpoint identity changed")
expected = {f"{service}-broker.sock" for service in services}
paths = list(directory.iterdir())
for path in paths:
    info = path.lstat()
    if (path.name not in expected or not stat.S_ISSOCK(info.st_mode)
            or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600):
        sys.exit("unexpected entry in Lima endpoint directory")
if operation == "verify":
    if {path.name for path in paths} != expected:
        sys.exit("incomplete Lima endpoint set")
elif operation == "release":
    for path in paths:
        path.unlink()
    directory.rmdir()
else:
    sys.exit("invalid Lima endpoint operation")
"""


def ssh_arguments(provider: Lima) -> list[str]:
    provider.check_ssh_config()
    return [
        SSH, "-F", provider.ssh_config, "-o", "BatchMode=yes", "-o", "ControlMaster=no",
        "-o", "ControlPath=none", "-o", "ExitOnForwardFailure=yes", "-o", "ConnectTimeout=5",
        "-o", "ServerAliveInterval=3", "-o", "ServerAliveCountMax=2",
        "-o", "StreamLocalBindMask=0177", "-o", "StreamLocalBindUnlink=no",
    ]


def endpoint(provider: Lima, operation: str, token: str, identity=(), services=()) -> str:
    if not LEASE_ID.fullmatch(token) or operation not in ("acquire", "verify", "release"):
        raise RelocationError("invalid Darwin broker lease operation")
    if operation != "acquire":
        name, inode, boot = identity
        if (not VM_NAME.fullmatch(name) or not name.startswith(f"{VM_PREFIX}{token}-")
                or type(inode) is not int or inode <= 0 or not re.fullmatch(r"[0-9a-f-]{36}", boot)
                or not set(services) <= set(BROKERS)):
            raise RelocationError("invalid Darwin broker endpoint record")
    command = [
        *ssh_arguments(provider), f"lima-{provider.instance}", "/usr/bin/python3", "-I", "-",
        operation, str(provider.uid), token, *(str(value) for value in identity), *services,
    ]
    result = subprocess.run(command, input=REMOTE, text=True, capture_output=True, timeout=15, check=False)
    if result.returncode:
        raise RelocationError(f"Lima broker endpoint {operation} failed: {result.stderr.strip()[:400]}")
    return result.stdout
