"""Pair Mac-local release materialization with the selected Linux-local DB."""
from __future__ import annotations

import json
import secrets
from contextlib import contextmanager
from pathlib import Path

import instance_state
import state_relocation as relocation
import state_transfer
from darwin_docker_state import DockerOwner
from darwin_state_control import _capture_archive, _stage_docker, _stopped_installation
from state_switch import SwitchControl


@contextmanager
def docker_release(engine: Path, *, command: str):
    """The host coordinates release work without opening its inactive DB."""
    if not instance_state.darwin_owner_managed(engine):
        yield None
        return
    native = instance_state.resolve(instance_config=engine / "instance.json", create=False)
    control = SwitchControl(native)
    with control.fence(exclusive=False):
        active = control.read(resume_release=True).active
    if active != "docker":
        yield None
        return
    with _stopped_installation(engine, command=command) as (engine, native, control):
        owner = control.read(resume_release=True)
        if owner.active != "docker":
            raise relocation.RelocationError(f"the Docker state owner changed before {command}")
        docker = DockerOwner(engine, native.instance_id, owner.binding)
        docker.run("check")
        yield DockerRelease(native, control, docker)


class DockerRelease:
    def __init__(self, native, control: SwitchControl, docker: DockerOwner):
        self.native = native
        self.control = control
        self.docker = docker
        self.record = control.read_release()

    def pending_target(self) -> str | None:
        if self.record is None:
            return None
        if self.record.phase == "rolling-back":
            raise relocation.RelocationError("a release rollback is pending; continue with ./sc rollback")
        return self.record.target if self.record.phase == "updating" else None

    def _capture(self) -> tuple[str, dict]:
        archive_id = secrets.token_hex(16)
        archive = self.control.archive_path(archive_id)
        manifest = _capture_archive(self.native, self.docker, "docker", archive)
        state_transfer.verify_archive(archive, self.native.instance_id, expected=manifest)
        print(f"Verified Mac release archive {archive_id} at {archive}", flush=True)
        return archive_id, manifest

    def _verify(self, archive_id: str, manifest: dict) -> Path:
        archive = self.control.archive_path(archive_id)
        state_transfer.verify_archive(archive, self.native.instance_id, expected=manifest)
        return archive

    def prepare(self, previous: str, target: str) -> None:
        if self.pending_target() is None:
            self.record = self.control.begin_release(previous, target, *self._capture())
        elif target != self.record.target or previous not in (self.record.previous, target):
            raise relocation.RelocationError("retry with the originally selected release or run ./sc rollback")
        self._verify(self.record.archive_id, self.record.archive)

    def reconcile(self) -> None:
        import migrate

        print(self.docker.run("release", migrate.source_digest()).decode(), end="")

    def finish(self) -> None:
        self._verify(self.record.archive_id, self.record.archive)
        self.record = self.control.finish_release(self.record)

    def rollback(self, current: str, *, validate, restore_engine) -> None:
        record = self.record
        if record is None or record.phase == "rolled-back":
            raise relocation.RelocationError("no paired Docker owner update is available to roll back")
        if current not in (record.previous, record.target) or (
            record.phase == "ready" and current != record.target
        ):
            raise relocation.RelocationError("the active engine ref does not match the paired Docker update")
        validate(record.previous)
        archive = self._verify(record.archive_id, record.archive)
        if record.phase != "rolling-back":
            record = self.control.begin_release_rollback(record, *self._capture())
        self._verify(record.later_archive_id, record.later_archive)
        arguments = record.archive_id, json.dumps(record.archive, separators=(",", ":"))
        _stage_docker(self.docker, archive, arguments)
        self.docker.run("rollback-release", *arguments, json.dumps(record.later_archive, separators=(",", ":")))
        self.docker.run("verify", *arguments)
        restore_engine(record.previous, installed_sha=record.target)
        self._verify(record.later_archive_id, record.later_archive)
        self.control.finish_release(record)
        print(f"Later Docker writes are retained in Mac archive {record.later_archive_id}")
