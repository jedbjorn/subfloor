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
ROOT_SLOTS = 8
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


def _publish_marker(fd: int, name: str, value: str) -> None:
    """Publish a complete receipt without replacing an existing entry.

    A crash may leave the staging file (or both names hardlinked). Neither
    state is trusted as proof of ownership. A fixed staging name bounds the
    number of leftovers even if publication repeatedly fails.
    """
    pending = name + ".pending"
    marker = os.open(pending, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                     0o600, dir_fd=fd)
    try:
        with os.fdopen(marker, "w") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(pending, name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
    finally:
        os.unlink(pending, dir_fd=fd)
    os.fsync(fd)


def _private_marker(info: os.stat_result) -> bool:
    return (stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
            and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1)


def _marker(fd: int, name: str = MARKER, *, create: str | None = None) -> str:
    """Read or exclusively create a private ownership marker."""
    try:
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        if create is None:
            raise ValueError("unrecognized managed scratch directory") from None
        _publish_marker(fd, name, create)
        info = os.stat(name, dir_fd=fd, follow_symlinks=False)
    # Reject links and special files before opening, and check the same inode
    # again after the no-follow open in case the marker was replaced.
    if not _private_marker(info):
        raise ValueError("unsafe scratch ownership marker")
    marker = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
    with os.fdopen(marker, "rb") as stream:
        opened = os.fstat(stream.fileno())
        if (not _private_marker(opened)
                or (opened.st_dev, opened.st_ino) != (info.st_dev, info.st_ino)):
            raise ValueError("unsafe scratch ownership marker")
        return stream.read(256).decode("ascii")


def _mounted(path: Path, mounts: list[Path]) -> bool:
    return path in mounts or os.path.ismount(path)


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
        if (_mounted(root / receipt, mounts) or _mounted(candidate, mounts)
                or any(point.is_relative_to(candidate) for point in mounts)):
            continue
        try:
            prefix, boot = _marker(root_fd, receipt).split("\n", 1)
            if prefix != instance or _digest(boot)[:12] != name:
                continue
            if str(uuid.UUID(boot)) != boot:
                continue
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
                # Inaccessible/read-only files may prevent removal. Keep the
                # receipt for a later retry; never change subtree permissions.
                shutil.rmtree(name, dir_fd=root_fd)
                os.unlink(receipt, dir_fd=root_fd)
            finally:
                os.close(fd)
        except (OSError, ValueError):
            # Unrecognized, inaccessible or partially removed trees are kept.
            continue


def _root_names(instance: str) -> list[str]:
    # Keep the original root and path length for existing installations. The
    # remaining deterministic slots are isolated recovery locations, not names
    # inside an unverified root. All slots carry the same full instance marker.
    hashes = [instance[:12]] + [
        _digest(f"{instance}/{slot}")[:12] for slot in range(1, ROOT_SLOTS)
    ]
    return [f"sc-{os.geteuid()}-{digest}" for digest in hashes]


def _use_root(base_fd: int, root: Path, instance: str, boot: str, *, allocate: bool) -> Path | None:
    """Validate and clean a known slot, allocating there only when requested."""
    generation = _digest(boot)[:12]
    receipt = generation + ".owner"
    mounts = _mountpoints() if sys.platform == "linux" else []
    if _mounted(root, mounts):
        raise ValueError("managed scratch root is a mount point")
    root_fd = _private_fd(base_fd, root.name, create=allocate)
    try:
        fcntl.flock(root_fd, fcntl.LOCK_EX)
        if _mounted(root / MARKER, mounts):
            raise ValueError("scratch instance marker is a mount point")
        create_root = instance if allocate and not os.listdir(root_fd) else None
        if _marker(root_fd, create=create_root) != instance:
            raise ValueError("scratch instance marker mismatch")
        # Cleanup can release disk space before publishing the next receipt.
        # Current-boot generations, including ones in other verified slots,
        # are always protected even if the current receipt is damaged.
        _cleanup(root, root_fd, instance, generation)
        if not allocate:
            return None
        if _mounted(root / generation, mounts) or _mounted(root / receipt, mounts):
            raise ValueError("managed scratch generation or receipt is a mount point")
        marker = instance + "\n" + boot
        # Never enroll an existing generation whose receipt disappeared. Its
        # files may be live, or may belong to an operator. Move to a fresh slot.
        create = marker if generation not in os.listdir(root_fd) else None
        if _marker(root_fd, receipt, create=create) != marker:
            raise ValueError("scratch boot marker mismatch")
        fd = _private_fd(root_fd, generation, create=True)
        os.close(fd)
        if not disk_backed(root / generation):
            raise ValueError("managed scratch is not disk-backed")
        return root / generation
    finally:
        os.close(root_fd)


def managed_directory(engine: Path) -> Path:
    instance = _digest(str(engine.resolve()))
    try:
        boot = str(uuid.UUID(process_identity.boot_id()))
    except (OSError, ValueError, AttributeError) as exc:
        raise OSError("Subfloor scratch unavailable: cannot determine a valid kernel boot UUID; "
                      "set TMPDIR to a private disk-backed directory") from exc
    names = _root_names(instance)
    errors = []
    selected = None
    for base in BASES:
        try:
            base = _trusted_directory(base, private=False)
            base_fd = os.open(base, DIR_FLAGS)
            try:
                for name in names:
                    root = base / name
                    try:
                        result = _use_root(base_fd, root, instance, boot, allocate=selected is None)
                        if result is not None:
                            selected = result
                    except (OSError, ValueError, RuntimeError) as exc:
                        if selected is None:
                            errors.append(f"{root}: {exc}")
            finally:
                os.close(base_fd)
        except (OSError, ValueError, RuntimeError) as exc:
            if selected is None:
                errors.append(f"{base}: {exc}")
    if selected is not None:
        return selected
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
