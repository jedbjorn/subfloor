"""Switch a stopped Mac installation between owner-local engine stores."""
from __future__ import annotations

import json
import os
import pwd
import secrets
import shutil
import sys
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import instance_state
import launchd_services
import state_relocation as relocation
import state_transfer
from darwin_docker_state import DockerOwner, bound_subprocess, check_checkout, selected_context
from state_switch import OWNERS, SwitchControl, SwitchReceipt


def _refuse_loaded_review(engine: Path) -> None:
    if launchd_services.ENGINE != engine:
        raise relocation.RelocationError("use the installation's own Mac state controller")
    if launchd_services.Job("review").loaded() is not None:
        raise relocation.MaintenanceBusy("unload the native review service with ./sc down first")


@contextmanager
def _stopped_installation(
    engine: Path, *, command: str,
) -> Iterator[tuple[Path, instance_state.InstanceState, SwitchControl]]:
    if sys.platform != "darwin":
        raise relocation.RelocationError("manage the state owner on the Mac host")
    engine = engine.resolve(strict=True)
    native = instance_state.resolve(instance_config=engine / "instance.json", create=False)
    control = SwitchControl(native)
    control.initialize()
    with control.fence(exclusive=True), relocation.exclusive_maintenance(native, command=command):
        _refuse_loaded_review(engine)
        relocation.refuse_live_database_owners(native.database)
        yield engine, native, control


def _capture_archive(
    native: instance_state.InstanceState, docker: DockerOwner, source: str, archive: Path,
) -> dict:
    if source == "native":
        return state_transfer.capture(native, archive)
    with tempfile.TemporaryFile(dir=archive.parent) as stream:
        docker.run("export", destination=stream)
        stream.seek(0)
        return state_transfer.read_stream(stream, archive, native.instance_id)


def _advance(
    native: instance_state.InstanceState, docker: DockerOwner, control: SwitchControl,
    record: SwitchReceipt,
) -> SwitchReceipt:
    archive = control.archive(record)
    if archive.exists() or archive.is_symlink() or record.manifest is not None:
        manifest = state_transfer.verify_archive(archive, native.instance_id, expected=record.manifest)
    else:
        manifest = _capture_archive(native, docker, record.source, archive)
    docker_target = record.destination == "docker"
    arguments = record.transfer, json.dumps(manifest, separators=(",", ":"))
    stage = native.root / f"switch-stage-{record.transfer}"

    if record.phase == "preparing":
        if docker_target:
            with tempfile.TemporaryFile(dir=control.root) as stream:
                state_transfer.write_stream(archive, native.instance_id, stream)
                stream.seek(0)
                docker.run("stage", *arguments, source=stream)
        else:
            state_transfer.stage(archive, stage, native.instance_id, expected=manifest)
        record = control.advance(record, "staged", manifest=manifest)
    if record.phase == "staged":
        record = control.advance(record, "publishing")
    if record.phase == "publishing":
        if docker_target:
            docker.run("publish", *arguments)
        else:
            state_transfer.publish(native, stage, expected=manifest)
        record = control.advance(record, "published")
    if docker_target:
        docker.run("verify", *arguments)
    else:
        state_transfer.verify_published(native, expected=manifest)
    state_transfer.verify_archive(archive, native.instance_id, expected=manifest)
    return control.advance(record, "ready")


def _resume(
    native: instance_state.InstanceState, docker: DockerOwner, control: SwitchControl,
    record: SwitchReceipt,
) -> SwitchReceipt:
    if record.phase == "preparing" and record.provision:
        docker.initialize_volume()
    docker.run("check")
    return _advance(native, docker, control, record)


def _sandbox_image(engine: Path, context: str) -> str:
    import install
    import sandbox_devkit

    docker_runner = bound_subprocess(context, timeout=600)
    plan = sandbox_devkit.image_plan(
        engine.parent, engine, install.harness_epoch(), user=pwd.getpwuid(os.getuid()).pw_name,
        uid=str(os.getuid()), gid=str(os.getgid()),
    )
    try:
        return sandbox_devkit.preflight_image(plan, runner=docker_runner)
    except sandbox_devkit.SandboxImageError:
        return sandbox_devkit.build_images(plan, runner=docker_runner)


def select_runtime(engine: Path, mode: str) -> None:
    """Apply the operator selection to the DB owner before the next launch."""
    from runtime import HOST, KEY, validate

    if validate(mode) == HOST:
        # A native-only install still has the same switch fence as the first
        # sandbox selection. Recheck under the fence before changing config.
        with _stopped_installation(engine, command="runtime-select") as (engine_root, _, _):
            if not instance_state.darwin_owner_managed(engine_root):
                instance_state.update_bound_instance_config(engine_root / "instance.json", {KEY: HOST})
                return
        switch_owner(engine, "native")
    else:
        switch_owner(engine, "docker")


def switch_owner(engine: Path, destination: str, *, image: str | None = None) -> SwitchReceipt:
    """Switch the DB owner or resume the same recorded publication after a failure."""
    if destination not in OWNERS:
        raise relocation.RelocationError("select the native or Docker state owner on macOS")
    with _stopped_installation(engine, command="state-switch") as (engine_root, native, control):
        if instance_state.darwin_owner_managed(engine_root):
            record = control.read()
            if record.phase != "ready" and (record.operation != "switch" or record.destination != destination):
                raise relocation.RelocationError(
                    f"recover the pending {record.operation} to {record.destination} before choosing an owner"
                )
            docker = DockerOwner(engine_root, native.instance_id, record.binding)
            docker.validate_backend()
            if record.phase == "ready":
                docker.run("check")
                if record.active == destination:
                    return record
                record = control.begin(record.active, destination, record.binding, previous=record)
        else:
            if destination != "docker":
                raise relocation.RelocationError("the initial state owner is native")
            if instance_state.active_database_path(engine_root) != native.database or not native.database.is_file():
                raise relocation.RelocationError("finish native private-state setup before switching owners")
            context = selected_context()
            if image is None:
                from sandbox_devkit import DEFAULT_PARENT_IMAGE

                check_checkout(engine_root.parent, context=context, image=DEFAULT_PARENT_IMAGE, pull="missing")
                image = _sandbox_image(engine_root, context)
            docker = DockerOwner.discover(engine_root, native.instance_id, image, context=context)
            docker.refuse_legacy_container(engine_root.parent)
            if docker.volume_exists():
                raise relocation.RelocationError("cannot prove ownership of an existing Docker state volume")
            record = control.begin("native", destination, docker.binding, previous=None)
        instance_state.update_bound_instance_config(
            engine_root / "instance.json", {instance_state.DARWIN_OWNER_MANAGED: True},
        )
        return _resume(native, docker, control, record)


def backup_owner(engine: Path) -> Path:
    """Return a new verified Mac archive of the selected, stopped database."""
    with _stopped_installation(engine, command="state-backup") as (engine_root, native, control):
        archive = control.archive_path(secrets.token_hex(16))
        if not instance_state.darwin_owner_managed(engine_root):
            state_transfer.capture(native, archive)
            return archive
        record = control.read()
        source = record.active
        docker = DockerOwner(engine_root, native.instance_id, record.binding)
        docker.run("check")
        _capture_archive(native, docker, source, archive)
        return archive


def restore_missing_volume(engine: Path, archive_id: str) -> SwitchReceipt:
    """Restore the exact missing Docker owner's DB from an explicitly selected backup."""
    with _stopped_installation(engine, command="state-restore") as (engine_root, native, control):
        record = control.read()
        archive = control.archive_path(archive_id)
        docker = DockerOwner(engine_root, native.instance_id, record.binding)
        docker.validate_backend()
        if record.operation == "restore" and record.phase != "ready":
            if record.transfer != archive_id:
                raise relocation.RelocationError("resume the restoration with the originally selected archive")
            state_transfer.verify_archive(archive, native.instance_id, expected=record.manifest)
        else:
            if record.active != "docker" or docker.volume_exists():
                raise relocation.RelocationError("restoration requires the selected Docker state volume to be missing")
            manifest = state_transfer.verify_archive(archive, native.instance_id)
            record = control.begin_archive_action(record, "restore", archive_id, manifest)
        return _resume(native, docker, control, record)


def remove_docker_state(engine: Path) -> Path:
    """Verify an external backup and remove the exact Docker volume, with retry."""
    with _stopped_installation(engine, command="state-remove") as (engine_root, native, control):
        record = control.read()
        docker = DockerOwner(engine_root, native.instance_id, record.binding)
        if record.operation != "remove":
            source = record.active
            docker.run("check")
            transfer = secrets.token_hex(16)
            archive = control.archive_path(transfer)
            manifest = _capture_archive(native, docker, source, archive)
            record = control.begin_archive_action(record, "remove", transfer, manifest)
        archive = control.archive(record)
        state_transfer.verify_archive(archive, native.instance_id, expected=record.manifest)
        if record.phase == "removed":
            docker.validate_backend(require_image=False)
            if docker.volume_exists():
                raise relocation.RelocationError("the removed state volume name is now in use")
            return archive
        docker.remove_volume()
        state_transfer.verify_archive(archive, native.instance_id, expected=record.manifest)
        control.advance(record, "removed")
        return archive


def clear_removed_native_state(engine: Path) -> Path:
    """Clear inactive DB artifacts, keeping operator files and Mac archives."""
    with _stopped_installation(engine, command="state-remove-native") as (_, native, control):
        record = control.read()
        if (record.operation, record.phase) != ("remove", "removed"):
            raise relocation.RelocationError("verify the removal archive before clearing Mac database files")
        state_transfer.verify_archive(control.archive(record), native.instance_id, expected=record.manifest)
        for path in (native.database, native.snapshot, native.database_generation):
            path.unlink(missing_ok=True)
        for suffix in ("-wal", "-shm", "-journal"):
            Path(str(native.database) + suffix).unlink(missing_ok=True)
        for stage in native.root.glob("switch-stage-*"):
            if not instance_state._valid_instance_id(stage.name.removeprefix("switch-stage-")):
                continue
            relocation._ensure_private_directory(stage, create=False)
            shutil.rmtree(stage)
        relocation._fsync_directory(native.root)
        return native.root


def rebind_runtime_image(engine: Path, image: str) -> None:
    """Verify a compatible replacement against the stopped, bound volume."""
    with _stopped_installation(engine, command="state-image-cutover") as (engine_root, native, control):
        record = control.read()
        if record.active != "docker":
            raise relocation.RelocationError("the Docker state owner changed before image cutover")
        current = DockerOwner(engine_root, native.instance_id, record.binding)
        image_id = current.runtime_image_id(image)
        if image_id != current.binding.image:
            candidate = DockerOwner(engine_root, native.instance_id, replace(record.binding, image=image_id))
            candidate.run("check")
            control.rebind_image(record, image_id)
