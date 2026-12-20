"""Private temporary storage for an instance's tool processes.

A boot generation is deliberately shared by CLI, service and detached children.
Only a different kernel boot proves that even untracked descendants are gone.
"""
from __future__ import annotations

import ctypes
import fcntl
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import uuid
from collections.abc import Mapping
from pathlib import Path

import process_identity

ENGINE = Path(__file__).resolve().parents[1]
TEMP_VARIABLES = ("TMPDIR", "TMP", "TEMP")
MARKER_VARIABLE = "SC_MANAGED_SCRATCH"
ENV_VARIABLES = (*TEMP_VARIABLES, "PYTEST_DEBUG_TEMPROOT", MARKER_VARIABLE)
BASES = (Path("/var/tmp"), Path("/tmp"))
# Linux statfs magic values. devtmpfs also uses TMPFS_MAGIC.
RAM_FILESYSTEMS = {0x01021994, 0x858458F6, 0x958458F6}
# Boot identity proves staleness only on a machine-local filesystem. A shared
# network filesystem could contain a live generation from another machine.
LOCAL_FILESYSTEMS = {
    0xEF53,       # ext2/3/4
    0x9123683E,   # btrfs
    0x58465342,   # xfs
    0x2FC12FC1,   # zfs
    0xF2F52010,   # f2fs
    0x794C7630,   # overlay (Docker's ordinary writable layer)
}
GENERATION = re.compile(r"[0-9a-f]{12}\Z")
MARKER = ".subfloor-scratch-v1"
DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _digest(value: str) -> str:
    return hashlib.sha256(os.fsencode(value)).hexdigest()


def _mountpoints() -> list[Path]:
    """Linux mountinfo, including bind mounts and paths containing spaces."""
    mounts = []
    for line in Path("/proc/self/mountinfo").read_text().splitlines():
        left, _ = line.split(" - ", 1)
        fields = left.split()
        mountpoint = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), fields[4])
        mounts.append(Path(mountpoint))
    return mounts


def _linux_fs_magic(path: Path) -> int | None:
    # statfs describes the actual mounted filesystem (including btrfs
    # subvolumes, whose st_dev need not equal the mountinfo device number).
    # Linux's struct statfs begins with a native long f_type. Reserve ample
    # aligned space for the remaining fields, which are ABI-dependent.
    buffer = (ctypes.c_long * 32)()
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.statfs(os.fsencode(path), ctypes.byref(buffer)) != 0:
        return None
    return buffer[0] & 0xFFFFFFFF


def disk_backed(path: Path) -> bool:
    if sys.platform == "darwin":
        # macOS's normal /private/var/tmp and user temp are on APFS.
        return True
    if sys.platform != "linux":
        return False
    magic = _linux_fs_magic(path)
    return magic is not None and magic not in RAM_FILESYSTEMS


def _trusted_directory(path: Path, *, private: bool) -> Path:
    if not path.is_absolute():
        raise ValueError("temporary directory must be absolute")
    # /var is a system symlink on macOS. Validate the canonical ancestry and
    # reject unsafe writable parents even when the final directory is private.
    path = path.resolve(strict=True)
    uid = os.geteuid()
    for parent in (path, *path.parents):
        info = parent.stat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid not in (0, uid):
            raise ValueError("untrusted temporary directory owner")
        if info.st_mode & 0o022 and not info.st_mode & stat.S_ISVTX:
            raise ValueError("untrusted writable temporary directory")
    info = path.stat()
    if private and (info.st_uid != uid or info.st_mode & 0o077):
        raise ValueError("temporary directory must be owner-only")
    if not os.access(path, os.W_OK | os.X_OK) or not disk_backed(path):
        raise ValueError("temporary directory must be writable and disk-backed")
    return path


def _override(raw: str | None) -> Path | None:
    if raw:
        try:
            return _trusted_directory(Path(raw), private=True)
        except (OSError, ValueError, RuntimeError):
            pass
    return None


def _private_fd(parent: int, name: str, *, create: bool) -> int:
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
        except FileExistsError:
            pass
    fd = os.open(name, DIR_FLAGS, dir_fd=parent)
    info = os.fstat(fd)
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o700:
        os.close(fd)
        raise ValueError("unsafe managed scratch directory")
    return fd


def _marker(fd: int, name: str = MARKER, *, create: str | None = None) -> str:
    """Read or exclusively create a private ownership marker."""
    try:
        marker = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    except FileNotFoundError:
        if create is None:
            raise ValueError("unrecognized managed scratch directory") from None
        marker = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=fd)
        with os.fdopen(marker, "w") as stream:
            stream.write(create)
        return create
    with os.fdopen(marker, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1):
            raise ValueError("unsafe scratch ownership marker")
        return stream.read(256).decode("ascii")


def _cleanup(root: Path, root_fd: int, instance: str, current: str) -> None:
    """Under the instance lock, remove only verified previous-boot directories."""
    if not shutil.rmtree.avoids_symlink_attacks:
        return
    # Refuse trees containing a mount, including same-device Linux bind mounts.
    if sys.platform == "linux" and _linux_fs_magic(root) not in LOCAL_FILESYSTEMS:
        return
    mounts = _mountpoints() if sys.platform == "linux" else []
    for receipt in os.listdir(root_fd):
        name = receipt.removesuffix(".owner")
        if receipt == name or name == current or not GENERATION.fullmatch(name):
            continue
        candidate = root / name
        if any(point.is_relative_to(candidate) for point in mounts):
            continue
        try:
            prefix, boot = _marker(root_fd, receipt).split("\n", 1)
            if prefix != instance or _digest(boot)[:12] != name:
                continue
            uuid.UUID(boot)
            try:
                fd = _private_fd(root_fd, name, create=False)
            except FileNotFoundError:
                # A crash after rmtree but before the receipt was removed.
                os.unlink(receipt, dir_fd=root_fd)
                continue
            try:
                if os.fstat(fd).st_dev != os.fstat(root_fd).st_dev:
                    continue
                if sys.platform == "darwin" and any(
                    os.path.ismount(Path(directory) / child)
                    for directory, children, _ in os.walk(candidate)
                    for child in children
                ):
                    continue
                # The root is private and all engine launches hold this lock.
                shutil.rmtree(name, dir_fd=root_fd)
                os.unlink(receipt, dir_fd=root_fd)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            # Unrecognized, inaccessible or partially removed trees are kept.
            continue


def managed_directory(engine: Path) -> Path:
    instance = _digest(str(engine.resolve()))
    boot = str(uuid.UUID(process_identity.boot_id()))
    generation = _digest(boot)[:12]
    name = f"sc-{os.geteuid()}-{instance[:12]}"
    errors = []
    for base in BASES:
        try:
            base = _trusted_directory(base, private=False)
            base_fd = os.open(base, DIR_FLAGS)
            try:
                root_fd = _private_fd(base_fd, name, create=True)
                try:
                    fcntl.flock(root_fd, fcntl.LOCK_EX)
                    root = base / name
                    # Never initialize a receipt or remove data through an
                    # unexpectedly mounted managed path.
                    if sys.platform == "linux" and any(
                        point in (root, root / generation) for point in _mountpoints()
                    ):
                        raise ValueError("managed scratch path is a mount point")
                    if os.path.ismount(root) or os.path.ismount(root / generation):
                        raise ValueError("managed scratch path is a mount point")
                    create_root = instance if not os.listdir(root_fd) else None
                    if _marker(root_fd, create=create_root) != instance:
                        raise ValueError("scratch instance marker mismatch")
                    marker = instance + "\n" + boot
                    # The receipt is kept beside the scratch tree so that an
                    # interrupted removal can still be recovered on next launch.
                    create = marker if generation not in os.listdir(root_fd) else None
                    if _marker(root_fd, generation + ".owner", create=create) != marker:
                        raise ValueError("scratch boot marker mismatch")
                    fd = _private_fd(root_fd, generation, create=True)
                    os.close(fd)
                    if not disk_backed(root / generation):
                        raise ValueError("managed scratch is not disk-backed")
                    _cleanup(root, root_fd, instance, generation)
                    return root / generation
                finally:
                    os.close(root_fd)
            finally:
                os.close(base_fd)
        except (OSError, ValueError, RuntimeError) as exc:
            errors.append(f"{base}: {exc}")
    raise OSError("Subfloor scratch unavailable; set TMPDIR to a private disk-backed directory ("
                  + "; ".join(errors) + ")")


def environment(source: Mapping[str, str], *, engine: Path = ENGINE) -> dict[str, str]:
    """Return only scratch-related variables to add to a child environment."""
    inherited = source.get(MARKER_VARIABLE)
    selected = None
    for key in TEMP_VARIABLES:
        raw = source.get(key)
        if raw != inherited:
            selected = _override(raw)
            if selected is not None:
                break
    managed = selected is None
    if managed:
        selected = managed_directory(engine)
    assert selected is not None
    result = dict.fromkeys(TEMP_VARIABLES, str(selected))
    # An inherited managed path from a different instance/namespace is never
    # treated as a deliberate operator override.
    result[MARKER_VARIABLE] = str(selected) if managed else ""
    if "PYTEST_DEBUG_TEMPROOT" in source:
        raw = source["PYTEST_DEBUG_TEMPROOT"]
        result["PYTEST_DEBUG_TEMPROOT"] = str(
            (_override(raw) if raw != inherited else None) or selected
        )
    return result


def configure_process(*, engine: Path = ENGINE) -> None:
    os.environ.update(environment(os.environ, engine=engine))
    # Imports may already have initialized Python's cached temp directory.
    tempfile.tempdir = os.environ["TMPDIR"]
