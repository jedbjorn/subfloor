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

    @property
    def active(self) -> str:
        if self.phase != "ready":
            raise instance_state.MaintenanceCutoverRequired(
                f"state switch is {self.phase}; recover the pending switch on the Mac host"
            )
        return self.destination

    def validate(self, instance_id: str) -> None:
        if self.instance_id != instance_id or not instance_state._valid_instance_id(self.transfer):
            raise relocation.RelocationError("switch receipt belongs to a different installation or transfer")
        if {self.source, self.destination} != OWNERS:
            raise relocation.RelocationError("unknown or ambiguous switch owners")
        if not isinstance(self.provision, bool) or (self.provision and self.source != "native"):
            raise relocation.RelocationError("invalid Docker volume provisioning state")
        if self.phase == "preparing":
            if self.manifest is not None:
                raise relocation.RelocationError("unexpected manifest for a switch in preparation")
        elif self.phase in {"staged", "publishing", "published", "ready"}:
            state_transfer.validate_manifest(self.manifest, instance_id)
        else:
            raise relocation.RelocationError("unknown switch phase")
        self.binding.validate(instance_id)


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
        return self.root / f"archive-{record.transfer}"

    def read(self) -> SwitchReceipt:
        relocation._ensure_private_directory(self.root, create=False)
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
        }
        if self.read() != record or next_phase.get(record.phase) != phase:
            raise relocation.RelocationError("cannot advance a stale or out-of-order switch receipt")
        if manifest is not None and record.phase != "preparing":
            raise relocation.RelocationError("cannot change the verified switch manifest")
        return self._write(replace(
            record, phase=phase, manifest=manifest if manifest is not None else record.manifest,
        ))
