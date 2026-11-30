"""Switch a stopped Mac installation between owner-local engine stores."""
from __future__ import annotations

import json
import sys
import tempfile
from pathlib import Path

import instance_state
import launchd_services
import state_relocation as relocation
import state_transfer
from darwin_docker_state import DockerOwner
from state_switch import OWNERS, SwitchControl, SwitchReceipt


def _refuse_loaded_review(engine: Path) -> None:
    if launchd_services.ENGINE != engine:
        raise relocation.RelocationError("use the installation's own Mac state controller")
    if launchd_services.Job("review").loaded() is not None:
        raise relocation.MaintenanceBusy("unload the native review service with ./sc down first")


def _external_archive(
    native: instance_state.InstanceState, docker: DockerOwner, record: SwitchReceipt, archive: Path,
) -> dict:
    if archive.exists() or archive.is_symlink() or record.manifest is not None:
        return state_transfer.verify_archive(archive, native.instance_id, expected=record.manifest)
    if record.source == "native":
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
    manifest = _external_archive(native, docker, record, archive)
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


def switch_owner(engine: Path, destination: str, *, image: str | None = None) -> SwitchReceipt:
    """Switch the DB owner or resume the same recorded publication after a failure."""
    if sys.platform != "darwin" or destination not in OWNERS:
        raise relocation.RelocationError("select the native or Docker state owner on macOS")
    engine = engine.resolve(strict=True)
    config = engine / "instance.json"
    native = instance_state.resolve(instance_config=config, create=False)
    control = SwitchControl(native)
    control.initialize()
    with control.fence(exclusive=True), relocation.exclusive_maintenance(native, command="state-switch"):
        _refuse_loaded_review(engine)
        relocation.refuse_live_database_owners(native.database)
        if instance_state.darwin_owner_managed(engine):
            record = control.read()
            if record.destination != destination and record.phase != "ready":
                raise relocation.RelocationError(
                    f"recover the pending switch to {record.destination} before choosing an owner"
                )
            docker = DockerOwner(engine, native.instance_id, record.binding)
            docker.validate_backend()
            if record.phase == "ready":
                docker.run("check")
                if record.active == destination:
                    return record
                record = control.begin(record.active, destination, record.binding, previous=record)
        else:
            if destination != "docker" or image is None:
                raise relocation.RelocationError("the first switch needs the existing Docker engine image")
            if instance_state.active_database_path(engine) != native.database or not native.database.is_file():
                raise relocation.RelocationError("finish native private-state setup before switching owners")
            docker = DockerOwner.discover(engine, native.instance_id, image)
            if docker.volume_exists():
                raise relocation.RelocationError("cannot prove ownership of an existing Docker state volume")
            record = control.begin("native", destination, docker.binding, previous=None)
        instance_state.update_bound_instance_config(config, {instance_state.DARWIN_OWNER_MANAGED: True})
        if record.phase == "preparing" and record.provision:
            docker.initialize_volume()
        docker.run("check")
        return _advance(native, docker, control, record)
