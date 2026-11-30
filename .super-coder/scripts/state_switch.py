"""Mac-local fence and recovery receipt for changing SQLite state owners."""
from __future__ import annotations

import os
import re
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, replace
from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, flock
from pathlib import Path

import instance_state
import state_relocation as relocation
import state_transfer

OWNERS = frozenset({"native", "docker"})
RECEIPT = "switch.json"
VERSION = 1
MIGRATION_RECEIPT = "owner-migration.json"
RELEASE_RECEIPT = "owner-release.json"


def receipt_path(instance_id: str, instance_root: Path) -> Path:
    return instance_root.parent / f"{instance_id}.state-switch" / RECEIPT


@dataclass(frozen=True)
class DockerBinding:
    context: str
    endpoint: str
    daemon: str
    volume: str
    image: str

    def validate(self, instance_id: str) -> None:
        if not re.fullmatch(r"[a-zA-Z0-9_.-]+", self.context):
            raise relocation.RelocationError("invalid Docker context name")
        if not self.endpoint.startswith("unix:///") or not self.daemon.strip():
            raise relocation.RelocationError("a bound local Docker daemon is required")
        if self.volume != "subfloor-state-" + instance_id:
            raise relocation.RelocationError("Docker volume does not match the installation")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", self.image):
            raise relocation.RelocationError("an immutable engine image is required")


@dataclass(frozen=True)
class SwitchReceipt:
    instance_id: str
    transfer: str
    source: str
    destination: str
    phase: str
    binding: DockerBinding
    manifest: dict | None
    provision: bool = False
    operation: str = "switch"

    @property
    def active(self) -> str:
        if self.operation == "remove":
            raise instance_state.MaintenanceCutoverRequired(
                f"Docker state removal is {self.phase}; finish removing this installation on the Mac host"
            )
        if self.phase != "ready":
            raise instance_state.MaintenanceCutoverRequired(
                f"state switch is {self.phase}; recover the pending switch on the Mac host"
            )
        return self.destination

    def validate(self, instance_id: str) -> None:
        if self.instance_id != instance_id or not instance_state._valid_instance_id(self.transfer):
            raise relocation.RelocationError("switch receipt belongs to a different installation or transfer")
        if not isinstance(self.provision, bool):
            raise relocation.RelocationError("invalid Docker volume provisioning state")
        allowed_phases = {"preparing", "staged", "publishing", "published", "ready"}
        if self.operation == "switch":
            valid_owner = {self.source, self.destination} == OWNERS and (
                not self.provision or self.source == "native"
            )
        elif self.operation == "restore":
            valid_owner = self.source == self.destination == "docker" and self.provision
        elif self.operation == "remove":
            valid_owner = self.source == self.destination and self.source in OWNERS and not self.provision
            allowed_phases = {"removing", "removed"}
        else:
            raise relocation.RelocationError("unknown state switch operation")
        if not valid_owner or self.phase not in allowed_phases:
            raise relocation.RelocationError("unknown or ambiguous switch owners or phase")
        if self.phase == "preparing" and self.operation == "switch":
            if self.manifest is not None:
                raise relocation.RelocationError("unexpected manifest for a switch in preparation")
        else:
            state_transfer.validate_manifest(self.manifest, instance_id)
        self.binding.validate(instance_id)


@dataclass(frozen=True)
class ReleaseReceipt:
    instance_id: str
    previous: str
    target: str
    archive_id: str
    archive: dict
    phase: str = "updating"
    later_archive_id: str | None = None
    later_archive: dict | None = None

    def validate(self, instance_id: str) -> None:
        if (
            self.instance_id != instance_id
            or not state_transfer._hex(self.previous, 40)
            or not state_transfer._hex(self.target, 40)
            or not instance_state._valid_instance_id(self.archive_id)
            or self.phase not in ("updating", "ready", "rolling-back", "rolled-back")
        ):
            raise relocation.RelocationError("invalid Docker owner release receipt")
        state_transfer.validate_manifest(self.archive, instance_id)
        if self.phase in ("rolling-back", "rolled-back"):
            if not instance_state._valid_instance_id(self.later_archive_id) or self.archive_id == self.later_archive_id:
                raise relocation.RelocationError("rollback requires a distinct archive of the current Docker state")
            state_transfer.validate_manifest(self.later_archive, instance_id)
        elif self.later_archive_id is not None or self.later_archive is not None:
            raise relocation.RelocationError("unexpected rollback archive in the Docker release receipt")


class SwitchControl:
    """Use one directory outside both database ownership roots."""

    def __init__(self, native: instance_state.InstanceState):
        self.instance_id = native.instance_id
        self.receipt = receipt_path(self.instance_id, native.root)
        self.root = self.receipt.parent

    def initialize(self) -> None:
        relocation._ensure_private_directory(self.root)

    @contextmanager
    def fence(self, *, exclusive: bool) -> Iterator[None]:
        relocation._ensure_private_directory(self.root, create=False)
        descriptor = relocation._safe_lock_file(self.root / "switch.lock")
        with os.fdopen(descriptor, "rb") as handle:
            try:
                flock(handle, (LOCK_EX if exclusive else LOCK_SH) | LOCK_NB)
            except BlockingIOError as exc:
                raise relocation.MaintenanceBusy(
                    "the Mac state switch fence is busy; stop the runtime and maintenance first"
                ) from exc
            yield

    def archive(self, record: SwitchReceipt) -> Path:
        record.validate(self.instance_id)
        return self.archive_path(record.transfer)

    def archive_path(self, transfer: str) -> Path:
        if not instance_state._valid_instance_id(transfer):
            raise relocation.RelocationError("invalid Mac state archive identifier")
        return self.root / f"archive-{transfer}"

    def read(self, *, resume_migration: bool = False, resume_release: bool = False) -> SwitchReceipt:
        relocation._ensure_private_directory(self.root, create=False)
        pending = self.root / MIGRATION_RECEIPT
        if not resume_migration and (pending.exists() or pending.is_symlink()):
            raise relocation.MaintenanceBusy("Docker owner migration is pending; check recovery with ./sc migrate")
        if not resume_release:
            release = self.read_release()
            if release is not None and release.phase in ("updating", "rolling-back"):
                verb = "update or ./sc rollback" if release.phase == "updating" else "rollback"
                raise relocation.MaintenanceBusy(f"Docker owner release is {release.phase}; recover with ./sc {verb}")
        instance_state._lstat_owned_regular(self.receipt, "state switch receipt", os.geteuid())
        raw = instance_state._load_json_object(self.receipt, "state switch receipt")
        if raw.pop("version", None) != VERSION:
            raise relocation.RelocationError("unrecognized state switch receipt version")
        try:
            binding = DockerBinding(**raw.pop("binding"))
            if not all(isinstance(value, str) for value in asdict(binding).values()):
                raise ValueError("malformed Docker binding")
            result = SwitchReceipt(binding=binding, **raw)
            result.validate(self.instance_id)
        except (KeyError, TypeError, ValueError) as exc:
            raise relocation.RelocationError("malformed state switch receipt") from exc
        return result

    def _write(self, record: SwitchReceipt) -> SwitchReceipt:
        record.validate(self.instance_id)
        relocation._atomic_write_json(self.receipt, {"version": VERSION, **asdict(record)})
        return record

    def begin(
        self, source: str, destination: str, binding: DockerBinding, *,
        previous: SwitchReceipt | None,
    ) -> SwitchReceipt:
        """Begin under the exclusive fence, or refuse a changed binding/receipt."""
        if previous is None:
            if source != "native" or self.receipt.exists() or self.receipt.is_symlink():
                raise relocation.RelocationError("cannot establish initial Mac state ownership")
        elif self.read() != previous or previous.active != source or previous.binding != binding:
            raise relocation.RelocationError("state owner or Docker binding changed before the switch")
        return self._write(SwitchReceipt(
            self.instance_id, secrets.token_hex(16), source, destination,
            "preparing", binding, None, provision=previous is None,
        ))

    def advance(
        self, record: SwitchReceipt, phase: str, *, manifest: dict | None = None,
    ) -> SwitchReceipt:
        """Advance exactly one durable phase while holding the exclusive fence."""
        next_phase = {
            "preparing": "staged", "staged": "publishing",
            "publishing": "published", "published": "ready",
            "removing": "removed",
        }
        if self.read() != record or next_phase.get(record.phase) != phase:
            raise relocation.RelocationError("cannot advance a stale or out-of-order switch receipt")
        if manifest is not None and (record.phase != "preparing" or record.manifest not in (None, manifest)):
            raise relocation.RelocationError("cannot change the verified switch manifest")
        return self._write(replace(
            record, phase=phase, manifest=manifest if manifest is not None else record.manifest,
        ))

    def begin_archive_action(
        self, previous: SwitchReceipt, operation: str, transfer: str, manifest: dict,
    ) -> SwitchReceipt:
        """Fence restoration or removal against an already-verified Mac archive."""
        if operation not in {"restore", "remove"} or self.read() != previous:
            raise relocation.RelocationError("cannot replace the current state switch receipt")
        active = previous.active
        phase = "preparing" if operation == "restore" else "removing"
        return self._write(SwitchReceipt(
            self.instance_id, transfer, active, active, phase, previous.binding, manifest,
            provision=operation == "restore", operation=operation,
        ))

    def rebind_image(self, previous: SwitchReceipt, image: str) -> SwitchReceipt:
        """Retain the exact owner identity while advancing the verified engine image."""
        if self.read() != previous or previous.active != "docker":
            raise relocation.RelocationError("cannot change a stale or inactive runtime image binding")
        return self._write(replace(previous, binding=replace(previous.binding, image=image)))

    def pending_migration(self) -> dict | None:
        path = self.root / MIGRATION_RECEIPT
        if not (path.exists() or path.is_symlink()):
            return None
        instance_state._lstat_owned_regular(path, "owner migration receipt", os.geteuid())
        record = instance_state._load_json_object(path, "owner migration receipt")
        if (
            record.get("version") != VERSION or record.get("instance_id") != self.instance_id
            or not instance_state._valid_instance_id(record.get("transfer"))
            or not state_transfer._hex(record.get("migration_digest"), 64)
            or record.get("phase") not in ("migrating", "restoring")
        ):
            raise relocation.RelocationError("invalid Docker owner migration receipt")
        state_transfer.validate_manifest(record.get("archive"), self.instance_id)
        return record

    def begin_migration(self, transfer: str, migration_digest: str, archive: dict) -> dict:
        if self.pending_migration() is not None or self.read().active != "docker":
            raise relocation.RelocationError("cannot begin a second Docker owner migration")
        record = {
            "version": VERSION, "instance_id": self.instance_id, "transfer": transfer,
            "phase": "migrating", "migration_digest": migration_digest, "archive": archive,
        }
        relocation._atomic_write_json(self.root / MIGRATION_RECEIPT, record)
        return record

    def begin_migration_restore(self, record: dict) -> dict:
        if self.pending_migration() != record:
            raise relocation.RelocationError("Docker owner migration receipt changed before recovery")
        record = {**record, "phase": "restoring"}
        relocation._atomic_write_json(self.root / MIGRATION_RECEIPT, record)
        return record

    def finish_migration(self, record: dict) -> None:
        if self.pending_migration() != record:
            raise relocation.RelocationError("Docker owner migration receipt changed during maintenance")
        (self.root / MIGRATION_RECEIPT).unlink()
        relocation._fsync_directory(self.root)

    def read_release(self) -> ReleaseReceipt | None:
        path = self.root / RELEASE_RECEIPT
        if not (path.exists() or path.is_symlink()):
            return None
        instance_state._lstat_owned_regular(path, "Docker owner release receipt", os.geteuid())
        raw = instance_state._load_json_object(path, "Docker owner release receipt")
        if raw.pop("version", None) != VERSION:
            raise relocation.RelocationError("unrecognized Docker owner release version")
        try:
            record = ReleaseReceipt(**raw)
        except TypeError as exc:
            raise relocation.RelocationError("malformed Docker owner release receipt") from exc
        record.validate(self.instance_id)
        return record

    def _write_release(self, record: ReleaseReceipt) -> ReleaseReceipt:
        record.validate(self.instance_id)
        relocation._atomic_write_json(self.root / RELEASE_RECEIPT, {"version": VERSION, **asdict(record)})
        return record

    def begin_release(self, previous: str, target: str, archive_id: str, archive: dict) -> ReleaseReceipt:
        if self.read().active != "docker":
            raise relocation.RelocationError("cannot begin a release outside the Docker state owner")
        return self._write_release(ReleaseReceipt(self.instance_id, previous, target, archive_id, archive))

    def begin_release_rollback(
        self, record: ReleaseReceipt, archive_id: str, archive: dict,
    ) -> ReleaseReceipt:
        if (
            self.read_release() != record or record.phase not in ("updating", "ready")
            or self.read(resume_release=True).active != "docker"
        ):
            raise relocation.RelocationError("cannot roll back a stale Docker owner release receipt")
        return self._write_release(replace(
            record, phase="rolling-back", later_archive_id=archive_id, later_archive=archive,
        ))

    def finish_release(self, record: ReleaseReceipt) -> ReleaseReceipt:
        phase = {"updating": "ready", "rolling-back": "rolled-back"}.get(record.phase)
        if self.read_release() != record or phase is None:
            raise relocation.RelocationError("cannot finish a stale Docker owner release receipt")
        return self._write_release(replace(record, phase=phase))
