"""Bounded access to one Mac installation's Linux-local engine state."""
from __future__ import annotations

import csv
import io
import json
import os
import platform
import secrets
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

LISTING_ROUNDS = 200
LISTING_TIMEOUT = 120
LISTING_ENDS = "listing-ends"
LISTING_RESTARTS = "listing-restarts"
LISTING_REMEDY = (
    "Use a file share that passes this check, for example a Lima instance with "
    "vmType vz and mountType virtiofs, or a different QEMU or Lima version, then retry"
)
# Runs in the container against a read-only bind of the checkout. A healthy
# share ends a directory listing after its last entry. The defect this finds
# starts the listing again once other files on the share have been opened,
# read and closed, so a reader that opens files while it lists (Git reading
# .git/worktrees) never reaches the end. A repeated name shows the restart.
# One open between the two reads was not always enough to show it, and a
# provider that has opened few files may not show it at all, so every round
# opens several files and the probe first opens every file it collected.
LISTING_PROBE = """
import os
import sys

root, rounds = sys.argv[1], int(sys.argv[2])
directories, files, pending = [], [], [root]
while pending and len(directories) < 64 and len(files) < 512:
    current = pending.pop(0)
    try:
        with os.scandir(current) as stream:
            entries = [entry for entry, _ in zip(stream, range(1024))]
        kinds = [(entry, entry.is_dir(follow_symlinks=False), entry.is_file(follow_symlinks=False))
                 for entry in entries]
    except OSError:
        continue
    if entries:
        directories.append(current)
    pending.extend(entry.path for entry, is_dir, _ in kinds if is_dir)
    files.extend(entry.path for entry, _, is_file in kinds if is_file)


def touch(path):
    try:
        with open(path, "rb") as handle:
            handle.read(1)
    except OSError:
        return False
    return True


def restarts(directory, others):
    seen = set()
    with os.scandir(directory) as stream:
        first = next(stream, None)
        if first is None or sum(touch(other) for other in others) < 2:
            return None
        seen.add(first.name)
        for entry in stream:
            if entry.name in seen:
                return True
            seen.add(entry.name)
            if len(seen) > 8192:
                return None
    return False


files = [path for path in files[:512] if touch(path)]
completed = 0
for index in range(rounds if files else 0):
    directory = directories[index % len(directories)]
    try:
        verdict = restarts(directory, [files[(index * 8 + step) % len(files)] for step in range(8)])
    except OSError:
        continue
    if verdict:
        print("listing-restarts", os.path.relpath(directory, root))
        raise SystemExit(0)
    completed += verdict is False
if completed < max(1, rounds // 2):
    raise SystemExit("the checkout has too few readable files to test directory listings")
print("listing-ends")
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


class ShareListingError(relocation.RelocationError):
    """The provider's file share cannot be listed reliably; the message carries the remedy."""


def check_listing(checkout: Path, *, context: str, image: str, pull: str = "never") -> None:
    """Refuse a share that restarts a directory listing after other files are read.

    The probe only reads: the checkout is bound read-only, with no network.
    """
    _, _, architecture = _daemon(context)
    name = f"sc-listing-probe-{secrets.token_hex(12)}"
    try:
        output = _docker(
            ["run", "--rm", "--name", name, "--pull", pull, "--platform", f"linux/{architecture}",
             "--network", "none", "--read-only",
             "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
             "--user", f"{os.getuid()}:{os.getgid()}",
             "--mount", _mount("bind", checkout, Path("/probe"), "readonly"),
             "--entrypoint", "python3", image, "-I", "-B", "-c", LISTING_PROBE,
             "/probe", str(LISTING_ROUNDS)],
            context=context, timeout=LISTING_TIMEOUT,
        )
    except (subprocess.TimeoutExpired, KeyboardInterrupt) as exc:
        try:
            _docker(["rm", "-f", name], context=context)
        except (relocation.RelocationError, OSError, subprocess.SubprocessError):
            pass
        if isinstance(exc, KeyboardInterrupt):
            raise
        raise ShareListingError(
            f"reading directories on the Docker provider's share of {checkout} did not finish "
            f"within {LISTING_TIMEOUT} seconds, so Git cannot be relied on to finish there either. "
            f"{LISTING_REMEDY}"
        ) from exc
    verdict = output.decode(errors="replace").strip()
    if verdict == LISTING_ENDS:
        return
    if verdict.split(" ", 1)[0] != LISTING_RESTARTS:
        raise relocation.RelocationError("the directory listing probe returned an inconclusive result")
    directory = verdict.partition(" ")[2] or "."
    raise ShareListingError(
        f"the Docker provider's file share of {checkout} restarts directory listings: after other "
        f"files on the share were read, listing {directory!r} returned its entries again instead of "
        "ending. Git never finishes over such a share, so every shell turn would hang. "
        f"{LISTING_REMEDY}"
    )


def check_checkout(checkout: Path, *, context: str, image: str, pull: str = "never") -> None:
    """Prove an ordinary checkout bind using only disposable files."""
    check_listing(checkout, context=context, image=image, pull=pull)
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

    def validate_backend(self, *, require_image: bool = True) -> None:
        binding = self.binding
        endpoint, daemon, arch = _daemon(binding.context)
        if (endpoint, daemon) != (binding.endpoint, binding.daemon):
            raise relocation.RelocationError("the bound Docker context or daemon changed")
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
        endpoint, daemon, architecture = _daemon(self.binding.context)
        if (endpoint, daemon) != (self.binding.endpoint, self.binding.daemon):
            raise relocation.RelocationError("the bound Docker context or daemon changed")
        return _image(self.binding.context, image, architecture)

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
