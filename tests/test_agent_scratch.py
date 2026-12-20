"""Synthetic storage, lifecycle and actual child-environment checks."""
from __future__ import annotations

import json
import os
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
    assert (foreign / "keep").read_text() == "unverified"
    assert (first.parent / forged_name).is_symlink()


def test_refuses_unverified_root_and_does_not_fall_back_to_ram(layout):
    _, disk, engine = layout
    root = disk / f"sc-{os.geteuid()}-{scratch._digest(str(engine.resolve()))[:12]}"
    root.mkdir(mode=0o700)
    (root / "operator").write_text("keep")
    with pytest.raises(OSError, match="scratch unavailable"):
        scratch.managed_directory(engine)
    assert (root / "operator").read_text() == "keep"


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


def test_interrupted_cleanup_can_resume(layout, monkeypatch):
    _, _, engine = layout
    first = scratch.managed_directory(engine)
    (first / "retained").write_text("old scratch")
    monkeypatch.setattr(scratch.process_identity, "boot_id", lambda: BOOT_TWO)
    real_remove = scratch.shutil.rmtree

    def interrupted(name, *, dir_fd):
        raise OSError("synthetic interruption")

    monkeypatch.setattr(scratch.shutil, "rmtree", interrupted)
    # The monkeypatch replaces a function attribute used in the safety check.
    interrupted.avoids_symlink_attacks = True
    second = scratch.managed_directory(engine)
    assert first.exists()
    assert first.with_name(first.name + ".owner").exists()
    monkeypatch.setattr(scratch.shutil, "rmtree", real_remove)
    assert scratch.managed_directory(engine) == second
    assert not first.exists()
