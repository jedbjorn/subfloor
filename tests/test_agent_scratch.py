"""Synthetic storage, lifecycle and actual child-environment checks."""
from __future__ import annotations

import errno
import json
import os
import stat
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / ".super-coder" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import agent_scratch as scratch  # noqa: E402, RUF100

BOOT_ONE = "11111111-1111-4111-8111-111111111111"
BOOT_TWO = "22222222-2222-4222-8222-222222222222"


@pytest.fixture
def layout(tmp_path, monkeypatch):
    ram = tmp_path / "ram"
    disk = tmp_path / "disk"
    for path in (ram, disk):
        path.mkdir(mode=0o700)
    engine = tmp_path / "repo" / ".super-coder"
    engine.mkdir(parents=True)
    monkeypatch.setattr(scratch, "BASES", (ram, disk))
    # Model both selection and cleanup from the same synthetic mount layout.
    # The fixture itself may live on either tmpfs or disk.
    monkeypatch.setattr(scratch, "_linux_fs_magic", lambda path: (
        0x01021994 if path.is_relative_to(ram) else 0x9123683E
    ))
    if sys.platform != "linux":
        monkeypatch.setattr(scratch, "disk_backed", lambda path: (
            scratch._linux_fs_magic(path) not in scratch.RAM_FILESYSTEMS
        ))
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_ONE)
    return ram, disk, engine


def test_ram_override_redirects_and_disk_override_is_preserved(layout):
    ram, disk, engine = layout
    result = scratch.environment({"TMPDIR": str(ram), "TMP": str(ram),
                                  "PYTEST_DEBUG_TEMPROOT": str(ram)}, engine=engine)
    selected = Path(result["TMPDIR"])
    assert selected.is_relative_to(disk)
    assert selected.stat().st_mode & 0o777 == 0o700
    assert selected.parent.stat().st_mode & 0o777 == 0o700
    assert all(result[key] == str(selected) for key in (*scratch.TEMP_VARIABLES,
                                                       "PYTEST_DEBUG_TEMPROOT"))
    assert result[scratch.MARKER_VARIABLE] == str(selected)
    override = disk / "operator"
    override.mkdir(mode=0o700)
    sentinel = override / "keep"
    sentinel.write_text("operator data")
    custom = scratch.environment({**result, "TEMP": str(override)}, engine=engine)
    assert all(custom[key] == str(override) for key in scratch.TEMP_VARIABLES)
    assert custom[scratch.MARKER_VARIABLE] == ""
    assert sentinel.read_text() == "operator data"


def test_overlay_seat_uses_private_local_directory(layout, monkeypatch):
    ram, _, engine = layout
    # Model Docker's disk-backed /tmp; no host credential/state mount is needed.
    monkeypatch.setattr(scratch, "_linux_fs_magic", lambda path: 0x794C7630)
    docker_env = scratch.environment({"SC_SANDBOX": "1"},
                                     engine=engine)
    assert Path(docker_env["TMPDIR"]).is_relative_to(ram)
    assert Path(docker_env["TMPDIR"]).stat().st_mode & 0o777 == 0o700
    other = scratch.environment(docker_env, engine=engine.with_name("other-engine"))
    assert other["TMPDIR"] != docker_env["TMPDIR"]


def test_concurrent_launches_and_detached_child_survive_same_boot(layout):
    _, _, engine = layout
    with ThreadPoolExecutor(max_workers=8) as pool:
        dirs = list(pool.map(lambda _: scratch.managed_directory(engine), range(24)))
    assert len(set(dirs)) == 1
    path = dirs[0]
    env = {**os.environ, **scratch.environment({}, engine=engine)}
    child = subprocess.Popen(
        [sys.executable, "-c", ("import tempfile,time,pathlib; "
         "p=pathlib.Path(tempfile.gettempdir())/'background'; "
         "p.write_text('active'); print(p, flush=True); time.sleep(20)")],
        env=env, stdout=subprocess.PIPE, text=True, start_new_session=True,
    )
    try:
        assert child.stdout is not None
        assert Path(child.stdout.readline().strip()) == path / "background"
        assert scratch.managed_directory(engine) == path
        assert (path / "background").read_text() == "active"
    finally:
        child.terminate()
        child.wait(timeout=5)
        child.stdout.close()
    # Writer exit/crash and recovery on the same boot keep resumed paths valid.
    assert scratch.managed_directory(engine) == path
    assert (path / "background").exists()


def test_previous_boot_recovery_and_unrelated_paths(layout, monkeypatch):
    _, disk, engine = layout
    first = scratch.managed_directory(engine)
    unrelated = disk / "unrelated"
    unrelated.mkdir()
    sentinel = unrelated / "keep"
    sentinel.write_text("unrelated")
    (first / "link").symlink_to(unrelated, target_is_directory=True)
    os.link(sentinel, first / "hardlink")
    (first / "crashed-tool").write_bytes(b"retained")
    # Even inside the owned root, a plausible name without a receipt is foreign.
    foreign = first.parent / "aaaaaaaaaaaa"
    foreign.mkdir(mode=0o700)
    (foreign / "keep").write_text("unverified")
    forged_boot = "33333333-3333-4333-8333-333333333333"
    forged_name = scratch._digest(forged_boot)[:12]
    (first.parent / forged_name).symlink_to(unrelated, target_is_directory=True)
    receipt = first.parent / (forged_name + ".owner")
    receipt.write_text(scratch._digest(str(engine.resolve())) + "\n" + forged_boot)
    receipt.chmod(0o600)
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    current = scratch.managed_directory(engine)
    assert current != first
    assert not first.exists()
    assert not first.with_name(first.name + ".owner").exists()
    assert sentinel.read_text() == "unrelated"
    assert sentinel.stat().st_nlink == 1
    assert (foreign / "keep").read_text() == "unverified"
    assert (first.parent / forged_name).is_symlink()


def test_unverified_root_recovers_without_claiming_operator_data(layout, monkeypatch):
    ram, disk, engine = layout
    root = disk / scratch._root_names(scratch._digest(str(engine.resolve())))[0]
    root.mkdir(mode=0o700)
    (root / "operator").write_text("keep")
    # A writer interrupted before publication may leave a staging file. It is
    # not an ownership receipt, even when its contents look legitimate.
    (root / (scratch.MARKER + ".pending")).write_text(scratch._digest(str(engine.resolve())))
    selected = scratch.managed_directory(engine)
    assert selected.is_relative_to(disk) and selected.parent != root
    assert not list(ram.iterdir())
    assert not (root / scratch.MARKER).exists()
    assert scratch.managed_directory(engine) == selected
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    assert scratch.managed_directory(engine).parent == selected.parent
    assert not selected.exists()
    assert (root / "operator").read_text() == "keep"


def test_all_recovery_slots_are_bounded_and_unverified_data_is_kept(layout):
    ram, disk, engine = layout
    names = scratch._root_names(scratch._digest(str(engine.resolve())))
    for name in names:
        root = disk / name
        root.mkdir(mode=0o700)
        (root / "operator").write_text("keep")
    for _ in range(2):
        with pytest.raises(OSError, match="scratch unavailable"):
            scratch.managed_directory(engine)
    assert {path.name for path in disk.iterdir()} == set(names)
    assert not list(ram.iterdir())
    assert all((disk / name / "operator").read_text() == "keep" for name in names)


@pytest.mark.parametrize("marker_kind", ["root", "generation"])
@pytest.mark.parametrize("damage", ["missing", "empty"])
def test_damaged_receipt_recovers_without_reenrolling_live_files(layout, monkeypatch, marker_kind, damage):
    ram, disk, engine = layout
    original = scratch.managed_directory(engine)
    live = original / "live"
    live.write_text("background data")
    marker = (original.parent / scratch.MARKER if marker_kind == "root"
              else original.with_name(original.name + ".owner"))
    if damage == "missing":
        marker.unlink()
    else:
        marker.write_bytes(b"")
    with ThreadPoolExecutor(max_workers=8) as pool:
        selected = list(pool.map(lambda _: scratch.managed_directory(engine), range(12)))
    assert len(set(selected)) == 1
    replacement = selected[0]
    assert replacement.parent != original.parent
    assert replacement.is_relative_to(disk) and not list(ram.iterdir())
    assert len(str(replacement)) == len(str(original))
    assert replacement.stat().st_mode & 0o777 == 0o700
    assert replacement.parent.stat().st_mode & 0o777 == 0o700
    assert live.read_text() == "background data"
    assert marker.exists() == (damage == "empty")
    if damage == "empty":
        assert marker.read_bytes() == b""
    assert len(list(disk.iterdir())) == 2
    (replacement / "retained").write_text("verified old boot")
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    assert scratch.managed_directory(engine) != replacement
    assert not replacement.exists()  # verified fallback is cleaned across boots
    assert live.read_text() == "background data"  # unknown ownership stays unknown
    if damage == "empty":
        assert marker.read_bytes() == b""
    else:
        assert not marker.exists()


@pytest.mark.parametrize("marker_kind", ["root", "generation"])
def test_failed_marker_write_is_atomic_and_retryable(layout, monkeypatch, marker_kind):
    ram, disk, engine = layout
    instance = scratch._digest(str(engine.resolve()))
    generation = scratch._digest(BOOT_ONE)[:12]
    marker_size = len(instance if marker_kind == "root" else instance + "\n" + BOOT_ONE)
    real_fsync = os.fsync

    def no_space(fd):
        info = os.fstat(fd)
        if stat.S_ISREG(info.st_mode) and info.st_size == marker_size:
            raise OSError(errno.ENOSPC, "synthetic marker write failure")
        real_fsync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(scratch.os, "fsync", no_space)
        with pytest.raises(OSError, match="scratch unavailable"):
            scratch.managed_directory(engine)
    assert not list(ram.iterdir())
    assert len(list(disk.iterdir())) == scratch.ROOT_SLOTS
    for root in disk.iterdir():
        # A failed publication leaves no empty/partial final receipt or staging
        # file. The root marker may already be verified when the boot write fails.
        expected = [] if marker_kind == "root" else [scratch.MARKER]
        assert sorted(path.name for path in root.iterdir()) == expected
    selected = scratch.managed_directory(engine)
    assert selected.parent.name == scratch._root_names(instance)[0]
    assert (selected.parent / scratch.MARKER).read_text() == instance
    assert (selected.parent / (generation + ".owner")).read_text() == instance + "\n" + BOOT_ONE
    marker_paths = (selected.parent / scratch.MARKER, selected.parent / (generation + ".owner"))
    assert all(path.stat().st_nlink == 1 for path in marker_paths)


@pytest.mark.parametrize("link_kind", ["symlink", "hardlink"])
def test_untrusted_root_marker_link_is_never_adopted(layout, monkeypatch, link_kind):
    _, disk, engine = layout
    instance = scratch._digest(str(engine.resolve()))
    root = disk / scratch._root_names(instance)[0]
    root.mkdir(mode=0o700)
    operator = disk / "operator"
    operator.write_text(instance)
    operator.chmod(0o600)
    marker = root / scratch.MARKER
    if link_kind == "symlink":
        marker.symlink_to(operator)
    else:
        os.link(operator, marker)
    (root / "keep").write_text("unknown")
    assert scratch.managed_directory(engine).parent != root
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    assert scratch.managed_directory(engine).parent != root
    assert operator.read_text() == instance
    assert (root / "keep").read_text() == "unknown"


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount namespace")
def test_mounts_in_managed_paths_are_preserved(layout, monkeypatch):
    _, disk, engine = layout
    first = scratch.managed_directory(engine)
    (first / "keep").write_text("mounted tree")
    receipt = first.with_name(first.name + ".owner")
    # A mounted receipt is wholly untrusted, even if its contents are valid.
    monkeypatch.setattr(scratch, "_mountpoints", lambda: [receipt])
    second = scratch.managed_directory(engine)
    assert second.parent != first.parent and second.is_relative_to(disk)
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    assert scratch.managed_directory(engine) != first
    assert (first / "keep").read_text() == "mounted tree"
    assert receipt.exists()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux mount namespace")
def test_nested_mount_blocks_stale_cleanup(layout, monkeypatch):
    _, _, engine = layout
    first = scratch.managed_directory(engine)
    nested = first / "nested"
    nested.mkdir()
    (nested / "keep").write_text("mounted tree")
    monkeypatch.setattr(scratch, "_mountpoints", lambda: [nested])
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    second = scratch.managed_directory(engine)
    assert (nested / "keep").read_text() == "mounted tree"
    monkeypatch.setattr(scratch, "_mountpoints", list)
    assert scratch.managed_directory(engine) == second
    assert not first.exists()


def test_invalid_boot_uuid_is_actionable(layout, monkeypatch):
    _, disk, engine = layout
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: "invalid")
    with pytest.raises(OSError, match="kernel boot UUID.*TMPDIR"):
        scratch.managed_directory(engine)
    assert not list(disk.iterdir())


def test_cached_python_tempdir_and_child_file_delivery(layout, monkeypatch):
    ram, disk, engine = layout
    for key in scratch.ENV_VARIABLES:
        monkeypatch.delenv(key, raising=False)
    # monkeypatch owns the restoration even though configure_process updates
    # these variables directly.
    for key in (*scratch.TEMP_VARIABLES, scratch.MARKER_VARIABLE):
        monkeypatch.setenv(key, str(ram))
    monkeypatch.setattr(tempfile, "tempdir", str(ram))
    scratch.configure_process(engine=engine)
    selected = Path(tempfile.gettempdir())
    assert selected.is_relative_to(disk)
    command = [sys.executable, "-c", ("import json,os,tempfile; "
               "f=tempfile.NamedTemporaryFile(delete=False); "
               "f.write(b'x'*4096); f.flush(); os.fsync(f.fileno()); f.close(); "
               "print(json.dumps([f.name, os.environ['TMP'], os.environ['TEMP']]))")]
    filename, tmp, temp = json.loads(subprocess.check_output(command, text=True))
    file = Path(filename)
    assert file.parent == selected == Path(tmp) == Path(temp)
    assert file.stat().st_size == 4096
    # The child exited while its file remains in the selected fixture directory.
    assert file.stat().st_blocks > 0
    file.unlink()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux statfs magic values")
@pytest.mark.parametrize("magic,expected", [
    (0x01021994, False), (0x858458F6, False), (0x958458F6, False),
    (0x794C7630, True), (0x9123683E, True), (None, False),
])
def test_linux_filesystem_classification(tmp_path, monkeypatch, magic, expected):
    monkeypatch.setattr(scratch, "_linux_fs_magic", lambda path: magic)
    assert scratch.disk_backed(tmp_path) is expected


@pytest.mark.skipif(sys.platform != "linux", reason="GNU statfs sanity check")
def test_real_linux_statfs_matches_private_fixture(tmp_path):
    magic = int(subprocess.check_output(["stat", "-f", "-c", "%t", str(tmp_path)], text=True), 16)
    assert scratch._linux_fs_magic(tmp_path) == magic
    assert scratch.disk_backed(tmp_path) is (magic not in scratch.RAM_FILESYSTEMS)


def test_interrupted_cleanup_can_resume(layout, monkeypatch):
    _, _, engine = layout
    first = scratch.managed_directory(engine)
    readonly = first / "readonly"
    readonly.mkdir()
    (readonly / "retained").write_text("old scratch")
    readonly.chmod(0o500)
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    real_remove = scratch.shutil.rmtree

    def interrupted(name, *, dir_fd):
        raise PermissionError("synthetic read-only subtree")

    monkeypatch.setattr(scratch.shutil, "rmtree", interrupted)
    # The monkeypatch replaces a function attribute used in the safety check.
    interrupted.avoids_symlink_attacks = True
    second = scratch.managed_directory(engine)
    assert first.exists()
    assert first.with_name(first.name + ".owner").exists()
    assert readonly.stat().st_mode & 0o777 == 0o500
    assert (readonly / "retained").read_text() == "old scratch"
    monkeypatch.setattr(scratch.shutil, "rmtree", real_remove)
    readonly.chmod(0o700)  # test owner makes the synthetic tree writable again
    assert scratch.managed_directory(engine) == second
    assert not first.exists()
