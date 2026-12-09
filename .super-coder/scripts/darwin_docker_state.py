"""Bounded access to one Mac installation's Linux-local engine state."""
from __future__ import annotations

import csv
import io
import json
import os
import platform
import secrets
import shlex
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import BinaryIO

import instance_state
import state_relocation as relocation
import state_transfer
from state_switch import DockerBinding

VOLUME_ROOT = Path("/var/lib/subfloor-state")
SCRIPTS_ROOT = Path("/opt/subfloor-state/scripts")
LABEL = "io.subfloor.instance-state"
DOCKER_TIMEOUT = 20
TRANSFER_TIMEOUT = 180
MACHINE_ARCH = {"arm64": "arm64", "aarch64": "arm64", "x86_64": "amd64", "amd64": "amd64"}
OPERATIONS = frozenset({
    "initialize", "check", "export", "stage", "publish", "verify", "migrate", "release", "rollback-release",
})

CHECKOUT_PROBE = """
import os
from pathlib import Path
from sys import argv

source = Path('/probe/from-mac')
uid, gid = int(argv[1]), int(argv[2])
if (source.stat().st_uid, source.stat().st_gid) != (uid, gid):
    raise SystemExit('Docker does not see the Mac file owner and group')
Path('/probe/from-linux').write_bytes(source.read_bytes())
"""


def _mount(kind: str, source: str | Path, target: Path, *flags: str) -> str:
    encoded = io.StringIO()
    csv.writer(encoded, lineterminator="\n").writerow(
        (f"type={kind}", f"source={source}", f"target={target}", *flags)
    )
    return encoded.getvalue().removesuffix("\n")


class DockerCommandTimeout(subprocess.TimeoutExpired):
    """A bounded Docker command ran out of time; `verb` is its subcommand."""

    def __init__(self, verb: str, cmd, timeout: float) -> None:
        super().__init__(cmd, timeout)
        self.verb = verb


def bound_subprocess(context: str, *, timeout: int, build_timeout: int | None = None):
    """Adapt the shared Docker tools to one context and bounded invocation.

    `docker build` is the one command whose healthy run is minutes to tens of
    minutes, so a caller that builds images gives it its own, longer bound.
    The shared Docker tools may pass a shorter `timeout` of their own for one
    command; it is honoured, and never lengthens the bound set here.
    """
    def run(command, **kwargs):
        if command[0] != "docker":
            raise relocation.RelocationError("the Docker context runner requires a Docker command")
        env = os.environ.copy()
        env.pop("DOCKER_HOST", None)
        env.pop("DOCKER_CONTEXT", None)
        verb = command[1] if len(command) > 1 else ""
        limit = build_timeout if build_timeout is not None and verb == "build" else timeout
        requested = kwargs.pop("timeout", None)
        if requested is not None:
            limit = min(limit, requested)
        argv = ["docker", "--context", context, *command[1:]]
        try:
            return subprocess.run(argv, env=env, timeout=limit, **kwargs)
        except subprocess.TimeoutExpired as exc:
            raise DockerCommandTimeout(verb, argv, limit) from exc

    return run


def _docker(
    args: list[str], *, context: str | None = None, timeout: int | None = DOCKER_TIMEOUT,
    source: BinaryIO | None = None, destination: BinaryIO | None = None,
) -> bytes:
    prefix = ["docker"]
    env = os.environ.copy()
    if context is not None:
        prefix.extend(("--context", context))
        env.pop("DOCKER_HOST", None)
        env.pop("DOCKER_CONTEXT", None)
    result = subprocess.run(
        [*prefix, *args], env=env, stdin=source or subprocess.DEVNULL,
        stdout=destination or subprocess.PIPE, stderr=subprocess.PIPE,
        timeout=timeout, check=False,
    )
    if result.returncode:
        detail = result.stderr.decode(errors="replace").strip()
        raise relocation.RelocationError(
            f"Docker {args[0]} failed: {detail or result.returncode}"
        )
    return result.stdout or b""


def _daemon(context: str) -> tuple[str, str, str]:
    endpoint = _docker(
        ["context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"],
        context=context,
    ).decode().strip()
    if not endpoint.startswith("unix:///"):
        raise relocation.RelocationError("select a local Docker context with a Unix endpoint")
    daemon = json.loads(_docker(["info", "--format", "{{json .}}"], context=context))
    architecture = MACHINE_ARCH.get(daemon.get("Architecture", ""))
    if (
        daemon.get("OSType") != "linux"
        or architecture is None
        or architecture != MACHINE_ARCH.get(platform.machine())
    ):
        raise relocation.RelocationError("the selected daemon must run Linux on the Mac's architecture")
    if not isinstance(daemon.get("ID"), str) or not daemon["ID"]:
        raise relocation.RelocationError("cannot identify the Docker daemon")
    return endpoint, daemon["ID"], architecture


def _image(context: str, image: str, architecture: str) -> str:
    inspected, = json.loads(_docker(["image", "inspect", image], context=context))
    if (
        (inspected.get("Os"), inspected.get("Architecture")) != ("linux", architecture)
        or not isinstance(inspected.get("Id"), str)
    ):
        raise relocation.RelocationError("build a compatible Subfloor sandbox image for this context")
    return inspected["Id"]


def selected_context() -> str:
    if os.environ.get("DOCKER_HOST") and not os.environ.get("DOCKER_CONTEXT"):
        raise relocation.RelocationError("select a named local Docker context instead of DOCKER_HOST")
    context = _docker(["context", "show"]).decode().strip()
    if not context or any(char.isspace() for char in context):
        raise relocation.RelocationError("cannot identify the selected Docker context")
    return context


def check_checkout(checkout: Path, *, context: str, image: str, pull: str = "never") -> None:
    """Prove an ordinary checkout bind using only disposable files."""
    _, _, architecture = _daemon(context)
    uid, gid = os.getuid(), os.getgid()
    with TemporaryDirectory(prefix=".sc-checkout-probe-", dir=checkout) as temporary:
        scratch = Path(temporary)
        name = scratch.name.lstrip(".")
        content = secrets.token_bytes(32)
        (scratch / "from-mac").write_bytes(content)
        try:
            _docker(
                ["run", "--rm", "--name", name, "--pull", pull, "--platform", f"linux/{architecture}",
                 "--network", "none", "--read-only",
                 "--cap-drop", "ALL", "--security-opt", "no-new-privileges", "--user", f"{uid}:{gid}",
                 "--mount", _mount("bind", scratch, Path("/probe")), "--entrypoint", "python3",
                 image, "-c", CHECKOUT_PROBE, str(uid), str(gid)],
                context=context, timeout=120,
            )
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            try:
                _docker(["rm", "-f", name], context=context)
            except (relocation.RelocationError, OSError, subprocess.SubprocessError):
                pass
            raise
        result = scratch / "from-linux"
        ownership = result.stat()
        if (ownership.st_uid, ownership.st_gid) != (uid, gid) or result.read_bytes() != content:
            raise relocation.RelocationError("the Mac checkout did not retain Linux writes and ownership")


class DockerOwner:
    """An exact context and volume, with no host DB or operator-artifact mount."""

    def __init__(self, engine: Path, instance_id: str, binding: DockerBinding):
        self.scripts = (engine / "scripts").resolve(strict=True)
        self.instance_id = instance_id
        self.binding = binding
        binding.validate(instance_id)

    @classmethod
    def discover(
        cls, engine: Path, instance_id: str, image: str, *, context: str | None = None,
    ) -> DockerOwner:
        context = context if context is not None else selected_context()
        endpoint, daemon, architecture = _daemon(context)
        binding = DockerBinding(
            context=context, endpoint=endpoint, daemon=daemon,
            volume=f"subfloor-state-{instance_id}", image=_image(context, image, architecture),
        )
        return cls(engine, instance_id, binding)

    def bound_daemon(self) -> str:
        """The bound daemon's architecture, once its context still answers as bound."""
        binding = self.binding
        try:
            endpoint, daemon, architecture = _daemon(binding.context)
        except relocation.RelocationError as exc:
            raise relocation.RelocationError(
                self._provider_refusal(f"could not be verified: {exc}")
            ) from exc
        if (endpoint, daemon) != (binding.endpoint, binding.daemon):
            raise relocation.RelocationError(self._provider_refusal(
                f"changed: context '{binding.context}' now reaches {endpoint} (daemon {daemon})"
            ))
        return architecture

    def _provider_refusal(self, problem: str) -> str:
        """Name the bound provider, the one the operator has now, and the remedy."""
        binding = self.binding
        lines = [
            f"the Docker provider bound to this installation {problem}",
            f"This installation's sandbox state is on Docker context '{binding.context}' "
            f"at {binding.endpoint} (daemon {binding.daemon}).",
        ]
        try:
            selected = selected_context()
        except (relocation.RelocationError, OSError, subprocess.SubprocessError):
            selected = None
        if selected is not None and selected != binding.context:
            lines.append(f"The selected Docker context is '{selected}'.")
        from darwin_lima import ENROLL, Lima  # it imports this module

        enrolled = Lima.recorded()
        if enrolled is not None and (enrolled.context, enrolled.endpoint, enrolled.daemon) != (
            binding.context, binding.endpoint, binding.daemon,
        ):
            lines.append(
                f"The enrolled Lima provider is '{enrolled.instance}' on context "
                f"'{enrolled.context}' at {enrolled.endpoint}; that enrollment does not "
                "apply to this installation."
            )
        socket_path = Path(binding.endpoint.removeprefix("unix://"))
        enroll = ENROLL.partition(" [")[0]
        if socket_path.name == "docker.sock" and socket_path.parent.name == "sock":
            enroll = shlex.join(
                ("./sc", "darwin-provider", "enroll", str(socket_path.parents[2]), socket_path.parents[1].name)
            )
        lines.append(
            "An installation stays on the provider that first held its sandbox state; "
            "changing provider is not supported. Start the bound provider, select its "
            f"context (`docker context use {binding.context}`), enroll it again with "
            f"`{enroll}` if another provider was enrolled since, then retry."
        )
        return "\n  ".join(lines)

    def validate_backend(self, *, require_image: bool = True) -> None:
        binding = self.binding
        arch = self.bound_daemon()
        if require_image and _image(binding.context, binding.image, arch) != binding.image:
            raise relocation.RelocationError("the bound Subfloor engine image is unavailable")

    def _invoke(self, *args: str, **kwargs) -> bytes:
        return _docker(list(args), context=self.binding.context, **kwargs)

    def volume_exists(self) -> bool:
        names = self._invoke("volume", "ls", "--format", "{{.Name}}").decode().splitlines()
        return self.binding.volume in names

    def verify_volume(self) -> None:
        volume, = json.loads(self._invoke("volume", "inspect", self.binding.volume))
        if (
            volume.get("Name") != self.binding.volume
            or volume.get("Driver") != "local"
            or volume.get("Scope") != "local"
            or volume.get("Options")
            or (volume.get("Labels") or {}).get(LABEL) != self.instance_id
        ):
            raise relocation.RelocationError("refusing a foreign or non-local engine state volume")

    def refuse_attached_containers(self) -> None:
        attached = self._invoke(
            "ps", "-a", "--filter", f"volume={self.binding.volume}", "--format", "{{.Names}}",
        )
        if attached.strip():
            raise relocation.MaintenanceBusy(
                "a container still owns the engine volume; run ./sc down on the bound context"
            )

    def refuse_legacy_container(self, checkout: Path) -> None:
        names = self._invoke("ps", "-a", "--format", "{{.Names}}").decode().splitlines()
        if f"sc-{checkout.name}" in names:
            raise relocation.MaintenanceBusy(
                "a legacy sandbox name is still in use on the selected context; "
                "identify and remove the old container before switching owners"
            )

    @property
    def container(self) -> str:
        return f"sc-{self.instance_id}"

    @property
    def network(self) -> str:
        return f"sc-net-{self.instance_id}"

    def runtime_container(self) -> dict | None:
        """Prove that the stable runtime name and volume still name this installation."""
        self.validate_backend(require_image=False)
        names = self._invoke("ps", "-a", "--format", "{{.Names}}").decode().splitlines()
        if self.container not in names:
            return None
        details, = json.loads(self._invoke("container", "inspect", self.container))
        mounted = [item for item in details.get("Mounts", ()) if item.get("Destination") == str(VOLUME_ROOT)]
        labels = details["Config"].get("Labels") or {}
        if (
            details.get("Name") != "/" + self.container
            or labels.get(LABEL) != self.instance_id
            or len(mounted) != 1
            or (mounted[0].get("Type"), mounted[0].get("Name")) != ("volume", self.binding.volume)
            or set(details["NetworkSettings"]["Networks"]) != {self.network}
        ):
            raise relocation.RelocationError("refusing a foreign container at the bound sandbox name")
        return details

    def validate_runtime_image(self, image: str) -> None:
        if self.runtime_image_id(image) != self.binding.image:
            raise relocation.RelocationError("the requested sandbox image differs from the bound engine image")

    def runtime_image_id(self, image: str) -> str:
        return _image(self.binding.context, image, self.bound_daemon())

    def export_running_backup(self, container: dict, destination: BinaryIO) -> None:
        """Export committed WAL pages from the exact running owner."""
        self.validate_backend()
        self.verify_volume()
        if container["Image"] != self.binding.image or not container["State"]["Running"]:
            raise relocation.RelocationError("could not prove the running sandbox image and state")
        self._invoke(
            "exec", "--user", f"{os.getuid()}:{os.getgid()}", "--workdir", "/",
            container["Id"], "python3", "-B", str(self.scripts / Path(__file__).name),
            self.instance_id, "runtime-backup", timeout=TRANSFER_TIMEOUT, destination=destination,
        )

    @property
    def volume_mount(self) -> str:
        return _mount("volume", self.binding.volume, VOLUME_ROOT, "volume-nocopy")

    def initialize_volume(self) -> None:
        """Create only the exact local volume during recorded setup or restoration."""
        self.validate_backend()
        if not self.volume_exists():
            created = self._invoke(
                "volume", "create", "--driver", "local",
                "--label", f"{LABEL}={self.instance_id}", self.binding.volume,
            )
            if created.decode().strip() != self.binding.volume:
                raise relocation.RelocationError("Docker returned an unexpected state volume")
        self.verify_volume()
        self.refuse_attached_containers()
        self._run_worker(
            "prepare-mount", [str(os.getuid()), str(os.getgid())], uid_gid="0:0",
        )
        self.run("initialize")

    def remove_volume(self) -> None:
        """Delete only the bound, quiescent engine volume without forcing Docker."""
        self.validate_backend(require_image=False)
        if not self.volume_exists():
            return
        self.run("check")
        removed = self._invoke("volume", "rm", self.binding.volume)
        if removed.decode().strip() != self.binding.volume or self.volume_exists():
            raise relocation.RelocationError("could not verify removal of the engine state volume")

    def _run_worker(
        self, operation: str, arguments: list[str], *, uid_gid: str,
        source: BinaryIO | None = None, destination: BinaryIO | None = None,
    ) -> bytes:
        name = f"{self.binding.volume}-maint-{secrets.token_hex(8)}"
        capabilities = ["--cap-drop", "ALL"]
        if operation == "prepare-mount":
            capabilities.extend(("--cap-add", "CHOWN", "--cap-add", "FOWNER", "--cap-add", "DAC_OVERRIDE"))
        entrypoint = SCRIPTS_ROOT / Path(__file__).name
        source_mounts = ["--mount", _mount("bind", self.scripts, SCRIPTS_ROOT, "readonly")]
        if operation == "migrate":
            source_mounts.extend(("--mount", _mount("bind", self.scripts.parent / "migrations", SCRIPTS_ROOT.parent / "migrations", "readonly")))
        if operation == "release":
            checkout = self.scripts.parent.parent
            native = instance_state.resolve(instance_config=self.scripts.parent / "instance.json", create=False)
            if native.instance_id != self.instance_id or native.root.is_relative_to(checkout):
                raise relocation.RelocationError("release requires host-private engine state outside the checkout")
            entrypoint = self.scripts / Path(__file__).name
            source_mounts = ["--mount", _mount("bind", checkout, checkout),
                             "-e", f"XDG_STATE_HOME={VOLUME_ROOT}",
                             "-e", f"{instance_state.DARWIN_VOLUME_STATE_ENV}=1"]
        command = [
            "run", "--rm", "--interactive", "--name", name, "--label", f"{LABEL}={self.instance_id}",
            "--pull", "never", "--network", "none", "--read-only",
            "--security-opt", "no-new-privileges", *capabilities, "--tmpfs", "/tmp:mode=1777",
            "--mount", self.volume_mount, *source_mounts,
            "--user", uid_gid, "--entrypoint", "python3", self.binding.image,
            "-B", str(entrypoint), self.instance_id, operation, *arguments,
        ]
        try:
            return self._invoke(
                *command, timeout=TRANSFER_TIMEOUT, source=source, destination=destination,
            )
        except (subprocess.TimeoutExpired, KeyboardInterrupt):
            self._remove_interrupted_worker(name)
            raise

    def _remove_interrupted_worker(self, name: str) -> None:
        try:
            self.validate_backend(require_image=False)
            owned = self._invoke(
                "ps", "-a", "--filter", f"name=^/{name}$", "--filter",
                f"label={LABEL}={self.instance_id}", "--format", "{{.Names}}",
            )
            if owned.decode().strip() == name:
                self._invoke("rm", "-f", name)
        except (OSError, subprocess.SubprocessError, relocation.RelocationError):
            # The next switch still demands proof that no container is attached.
            pass

    def run(
        self, operation: str, *arguments: str,
        source: BinaryIO | None = None, destination: BinaryIO | None = None,
    ) -> bytes:
        if operation not in OPERATIONS:
            raise relocation.RelocationError("unsupported state owner operation")
        self.validate_backend()
        self.verify_volume()
        self.refuse_attached_containers()
        return self._run_worker(
            operation, list(arguments), uid_gid=f"{os.getuid()}:{os.getgid()}",
            source=source, destination=destination,
        )


def _prepare_mount(uid: int, gid: int) -> None:
    if not any(VOLUME_ROOT.iterdir()):
        os.chown(VOLUME_ROOT, uid, gid)
        VOLUME_ROOT.chmod(0o700)
    info = VOLUME_ROOT.stat()
    if (info.st_uid, info.st_gid, info.st_mode & 0o777) != (uid, gid, 0o700):
        raise relocation.RelocationError("state volume has unexpected ownership or permissions")


def _worker(instance_id: str, operation: str, arguments: list[str]) -> None:
    if not instance_state._valid_instance_id(instance_id):
        raise relocation.RelocationError("invalid state owner identity")
    if operation == "prepare-mount":
        _prepare_mount(*(int(part) for part in arguments))
        return
    if operation not in OPERATIONS and operation != "runtime-backup":
        raise relocation.RelocationError("unsupported state owner operation")
    with TemporaryDirectory() as temporary:
        scratch = Path(temporary)
        instance_config = scratch / "instance.json"
        relocation._atomic_write_json(instance_config, {"instance_id": instance_id})
        state = instance_state.resolve(
            instance_config=instance_config, state_home=VOLUME_ROOT, create=operation == "initialize",
        )
        if operation == "runtime-backup":
            if arguments or not os.environ.get(instance_state.DARWIN_VOLUME_STATE_ENV):
                raise relocation.RelocationError("live backup must run in the bound engine container")
            with relocation.shared_runtime(state, command="owner-live-backup"):
                archive = scratch / "archive"
                state_transfer.capture_running_backup(state, archive)
                state_transfer.write_stream(archive, instance_id, sys.stdout.buffer)
            return
        with relocation.exclusive_maintenance(state, command=f"owner-{operation}"):
            relocation.refuse_live_database_owners(state.database)
            if operation in ("migrate", "release"):
                import migrate

                if arguments != [migrate.source_digest()]:
                    raise relocation.RelocationError("the installed migration sources changed before execution")
                instance_state._lstat_owned_regular(state.database, "live database", os.geteuid())
                if operation == "release":
                    import update

                    if not os.environ.get(instance_state.DARWIN_VOLUME_STATE_ENV):
                        raise relocation.RelocationError("release reconciliation requires the selected Docker state mount")
                    if instance_state.active_database_path(update.ENGINE) != state.database:
                        raise relocation.RelocationError("the release checkout is bound to a different engine database")
                    update.bind_cutover_state(state.database)
                migrate.migrate(str(state.database), backup=False)
                if operation == "release":
                    update.reconcile_database()
                    update.snapshot_under_cutover()
                if arguments != [migrate.source_digest()]:
                    raise relocation.RelocationError("the installed migration sources changed during execution")
                relocation.database_fingerprint(state.database)
            elif operation == "export":
                archive = scratch / "archive"
                state_transfer.capture(state, archive)
                state_transfer.write_stream(archive, instance_id, sys.stdout.buffer)
            elif operation in {"stage", "publish", "verify", "rollback-release"}:
                if len(arguments) != (3 if operation == "rollback-release" else 2):
                    raise relocation.RelocationError("invalid state publication arguments")
                transfer_id, raw_manifest = arguments[:2]
                if not instance_state._valid_instance_id(transfer_id):
                    raise relocation.RelocationError("invalid state transfer identifier")
                expected = json.loads(raw_manifest)
                state_transfer.validate_manifest(expected, instance_id)
                stage = state.root / f"switch-stage-{transfer_id}"
                if operation == "stage":
                    received = scratch / "received"
                    state_transfer.read_stream(sys.stdin.buffer, received, instance_id, expected=expected)
                    state_transfer.stage(received, stage, instance_id, expected=expected)
                elif operation == "publish":
                    state_transfer.publish(state, stage, expected=expected)
                elif operation == "rollback-release":
                    replaced_archive = json.loads(arguments[2])
                    state_transfer.validate_manifest(replaced_archive, instance_id)
                    state_transfer.publish(state, stage, expected=expected, replaced_archive=replaced_archive)
                else:
                    state_transfer.verify_published(state, expected=expected)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        sys.exit("state owner: instance and operation required")
    try:
        _worker(argv[0], argv[1], argv[2:])
    except (instance_state.InstanceStateError, relocation.RelocationError, OSError, ValueError) as exc:
        sys.exit(f"state owner: {exc}")
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    sys.exit(run_cli(main, sys.argv[1:]))
