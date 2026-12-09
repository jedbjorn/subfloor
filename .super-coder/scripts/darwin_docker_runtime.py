"""Mac-side lifecycle guard for the container using a bound engine volume."""
from __future__ import annotations

import json
import os
import secrets
import select
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from contextlib import ExitStack, contextmanager
from fcntl import F_GETFL, F_SETFL, LOCK_EX, LOCK_NB, fcntl, flock
from pathlib import Path

import instance_state
import state_relocation as relocation
import state_transfer
from broker_client_socket import DARWIN_ENDPOINTS, DARWIN_MARKER
from darwin_broker_forward import broker_binding
from darwin_broker_forward import lease as broker_lease
from darwin_broker_forward import recover as recover_brokers
from darwin_docker_state import LABEL, VOLUME_ROOT, DockerOwner, _mount, check_listing
from darwin_sidecar import SandboxSidecar
from state_switch import SwitchControl

START_TIMEOUT = 600
RUNTIME_LOCK = "docker-runtime.lock"
SIDECAR_LOCK = "docker-sidecar.lock"
LIFECYCLE_ERRORS = (instance_state.InstanceStateError, relocation.RelocationError, OSError, subprocess.SubprocessError)


@contextmanager
def bound_owner(engine: Path) -> Iterator[tuple[SwitchControl, DockerOwner]]:
    """Hold the Mac fence while a Docker lifecycle action accesses owner state."""
    if sys.platform != "darwin" or not instance_state.darwin_owner_managed(engine):
        raise relocation.RelocationError("macOS sandbox needs a verified owner-local Docker state volume")
    native = instance_state.resolve(instance_config=engine / "instance.json", create=False)
    control = SwitchControl(native)
    with control.fence(exclusive=False):
        record = control.read()
        if record.active != "docker":
            raise relocation.RelocationError("switch the stopped installation to the Docker owner first")
        docker = DockerOwner(engine, native.instance_id, record.binding)
        docker.validate_backend(require_image=False)
        docker.verify_volume()
        yield control, docker


def docker_arguments(
    args: Sequence[str], checkout: Path, docker: DockerOwner, *, image: str, user: str,
    verified_bridge: str | None = None,
) -> list[str]:
    """Use the exact Linux-local volume and image with one portable checkout bind."""
    result = list(args)
    try:
        image_index = result.index(image)
        checkout_index = result.index(f"{checkout}:{checkout}")
        home_index, = (index for index, arg in enumerate(result) if arg.startswith("HOME="))
        restart_index = result.index("--restart") + 1
    except ValueError as exc:
        raise relocation.RelocationError("Mac sandbox launch needs the expected checkout, home and image") from exc
    if (
        checkout_index == 0 or result[checkout_index - 1] != "-v"
        or home_index == 0 or result[home_index - 1] != "-e"
        or restart_index >= len(result)
    ):
        raise relocation.RelocationError("Mac sandbox launch has an invalid checkout or home option")
    result[image_index] = docker.binding.image
    result[checkout_index - 1:checkout_index + 1] = ["--mount", _mount("bind", checkout, checkout)]
    result[home_index] = f"HOME=/home/{user}"
    result[restart_index] = "no"
    networks = [result[index + 1] for index, arg in enumerate(result[:image_index]) if arg == "--network"]
    network = docker.network
    if networks and networks != [network]:
        raise relocation.RelocationError("Mac sandbox must use this installation's private Docker network")
    if networks and verified_bridge is not None:
        result[result.index("--network") + 1] = verified_bridge
    return [
        *([] if networks else ["--network", verified_bridge or network]),
        "--label", f"{LABEL}={docker.instance_id}", "--mount", docker.volume_mount,
        "-e", f"XDG_STATE_HOME={VOLUME_ROOT}", "-e", f"{instance_state.DARWIN_VOLUME_STATE_ENV}=1",
        *result,
    ]


@contextmanager
def sidecar_control(control: SwitchControl, docker: DockerOwner) -> Iterator[SandboxSidecar]:
    descriptor = relocation._safe_lock_file(control.root / SIDECAR_LOCK)
    with os.fdopen(descriptor, "rb"):
        try:
            flock(descriptor, LOCK_EX | LOCK_NB)
        except BlockingIOError as exc:
            raise relocation.MaintenanceBusy("another operation is managing this installation's private network") from exc
        yield SandboxSidecar(docker)


def _wait_for_runtime(docker: DockerOwner, container_id: str | None = None) -> None:
    while True:
        try:
            current = docker.runtime_container()
            if (current is None or not current["State"]["Running"]
                    or (container_id is not None and current["Id"] != container_id)):
                return
            docker._invoke("wait", current["Id"], timeout=None)
        except LIFECYCLE_ERRORS as exc:
            print(f"cannot verify that the sandbox stopped: {exc}", file=sys.stderr, flush=True)
            time.sleep(3)


def _report(fd: int, rc: int, message: str = "") -> None:
    with os.fdopen(fd, "wb", buffering=0) as stream:
        try:
            stream.write(json.dumps({"exit": rc, "message": message[:2048]}).encode())
        except BrokenPipeError:
            pass  # The terminal left. Retain the fence for any started container.


def _supervise(status_fd: int) -> int:
    import sandbox_devkit

    args = json.load(sys.stdin)
    cmd, checkout, engine, epoch, user, uid, gid, extra = sandbox_devkit._arguments(args)
    if cmd != "launch-container" or len(extra) < 3 or extra[1] != "--":
        _report(status_fd, 1, "invalid Mac sandbox startup request")
        return 1
    try:
        with bound_owner(engine) as (control, docker):
            if extra[0] != docker.container:
                raise relocation.RelocationError("sandbox name does not match this installation")
            os.environ.pop("DOCKER_HOST", None)
            os.environ["DOCKER_CONTEXT"] = docker.binding.context
            descriptor = relocation._safe_lock_file(control.root / RUNTIME_LOCK)
            with os.fdopen(descriptor, "rb"):
                _supervise_container(status_fd, descriptor, control, docker, checkout, engine, epoch, user, uid, gid, extra[2:])
    except (*LIFECYCLE_ERRORS, sandbox_devkit.SandboxImageError) as exc:
        _report(status_fd, 1, str(exc))
        return 1
    return 0


def _supervise_container(status_fd, descriptor, control, docker, checkout, engine, epoch, user, uid, gid, args) -> None:
    import sandbox_devkit

    try:
        flock(descriptor, LOCK_EX | LOCK_NB)
    except BlockingIOError:
        existing = docker.runtime_container()
        if existing and existing["State"]["Running"]:
            _report(status_fd, 0, "sandbox already running on the bound Docker context")
            return
        raise relocation.MaintenanceBusy("another Mac sandbox launch is still in progress") from None
    existing = docker.runtime_container()
    if existing:
        if not existing["State"]["Running"]:
            raise relocation.MaintenanceBusy("the sandbox container stopped; run ./sc down before launching")
        _report(status_fd, 0, "sandbox already running on the bound Docker context")
        _wait_for_runtime(docker, existing["Id"])
    else:
        docker.refuse_attached_containers()
        plan = sandbox_devkit.image_plan(checkout, engine, epoch, user=user, uid=uid, gid=gid)
        image = sandbox_devkit._selected_tag(plan)
        docker.validate_runtime_image(image)
        with ExitStack() as stack:
            started_id = None
            try:
                with sidecar_control(control, docker):
                    bridge = preflight(docker, keep_network=True)
                    arguments = docker_arguments(
                        args, checkout, docker, image=image, user=user, verified_bridge=bridge,
                    )
                    source = stack.enter_context(broker_lease(control, docker, arguments, user=user, uid=uid))
                    arguments[:0] = ["-e", f"{DARWIN_MARKER}=1"]
                    if source:
                        arguments[:0] = ["--mount", _mount("bind", source, DARWIN_ENDPOINTS, "readonly")]
                    sandbox_devkit.launch_container(
                        plan, docker.container, arguments, replace_existing=False, darwin_brokers=source,
                    )
                    if source:
                        started = docker.runtime_container()
                        if not started or not started["State"]["Running"]:
                            raise relocation.RelocationError("the broker lease's sandbox exited during startup")
                        started_id = started["Id"]
                        mounted = [m for m in started["Mounts"] if m["Destination"] == str(DARWIN_ENDPOINTS)]
                        if len(mounted) != 1 or (
                            mounted[0]["Type"], mounted[0]["Source"], mounted[0]["RW"],
                        ) != ("bind", source, False):
                            docker._invoke("rm", "-f", started_id)
                            raise relocation.RelocationError("Docker did not mount the broker lease read-only")
            except (*LIFECYCLE_ERRORS, sandbox_devkit.SandboxImageError) as exc:
                _report(status_fd, 1, str(exc))
            else:
                _report(status_fd, 0)
            _wait_for_runtime(docker, started_id)


def launch(engine: Path, args: Sequence[str]) -> None:
    """Wait for startup while the detached Mac process retains the runtime fence."""
    native = instance_state.resolve(instance_config=engine / "instance.json", create=False)
    if native.root.is_relative_to(engine.parent.resolve()):
        raise relocation.RelocationError("Mac engine state must stay outside the sandbox checkout mount")
    _prepare_runtime_image(engine, args)
    with bound_owner(engine) as (control, _), open_runtime_log(control) as log:
        read_fd, write_fd = os.pipe()
        with os.fdopen(read_fd) as result, os.fdopen(write_fd, "w") as report:
            child = subprocess.Popen(
                [sys.executable, str(Path(__file__).resolve()), "supervise", str(write_fd)],
                stdin=subprocess.PIPE, stdout=log, stderr=log, start_new_session=True, pass_fds=(write_fd,),
            )
            report.close()
            assert child.stdin is not None
            with child.stdin as stream:
                stream.write(json.dumps(list(args)).encode())
            if not select.select([result], [], [], START_TIMEOUT)[0]:
                raise relocation.RelocationError(f"sandbox startup still pending; see {log.name}")
            try:
                outcome = json.load(result)
            except ValueError as exc:
                raise relocation.RelocationError(f"sandbox startup produced no receipt; see {log.name}") from exc
            if outcome["exit"]:
                raise relocation.RelocationError(f"sandbox startup failed: {outcome['message']}; see {log.name}")
            if outcome["message"]:
                print(outcome["message"])


def _prepare_runtime_image(engine: Path, args: Sequence[str]) -> None:
    import sandbox_devkit
    from darwin_state_control import rebind_runtime_image

    _, checkout, _, epoch, user, uid, gid, _ = sandbox_devkit._arguments(args)
    plan = sandbox_devkit.image_plan(checkout, engine, epoch, user=user, uid=uid, gid=gid)
    image = sandbox_devkit._selected_tag(plan)
    with bound_owner(engine) as (_, docker):
        if docker.runtime_container() is not None or docker.runtime_image_id(image) == docker.binding.image:
            return
    rebind_runtime_image(engine, image)


def preflight(docker: DockerOwner, *, keep_network: bool = False) -> str:
    import darwin_bridge
    import ports

    # A share that restarts directory listings hangs Git on every turn, and
    # can start doing so after the install-time check passed.
    check_listing(
        docker.scripts.parent.parent, context=docker.binding.context, image=docker.binding.image,
    )
    try:
        targets = darwin_bridge.installation_ports(ports.resolve(), checkout=docker.scripts.parent.parent)
    except (KeyError, TypeError, ValueError) as exc:
        raise relocation.RelocationError("cannot determine the Mac sandbox's review and engine-ops ports") from exc
    return darwin_bridge.validate(docker, targets, keep_network=keep_network)


def backup_runtime(control: SwitchControl, docker: DockerOwner) -> Path:
    """Save a Mac-held archive before a bounce, with no inactive-owner DB access."""
    archive = control.archive_path(secrets.token_hex(16))
    with tempfile.TemporaryFile(dir=control.root) as stream:
        container = docker.runtime_container()
        if container and container["State"]["Running"]:
            docker.export_running_backup(container, stream)
        else:
            descriptor = relocation._safe_lock_file(control.root / RUNTIME_LOCK)
            with os.fdopen(descriptor, "rb"):
                try:
                    flock(descriptor, LOCK_EX | LOCK_NB)
                except BlockingIOError as exc:
                    raise relocation.MaintenanceBusy("sandbox lifecycle is busy; retry the backup") from exc
                docker.run("export", destination=stream)
        stream.seek(0)
        state_transfer.read_stream(stream, archive, docker.instance_id)
    return archive


@contextmanager
def open_runtime_log(control: SwitchControl):
    path = control.root / "docker-runtime.log"
    descriptor = relocation._safe_lock_file(path)
    with open(path, "a", opener=lambda _path, _flags: descriptor) as stream:
        fcntl(descriptor, F_SETFL, fcntl(descriptor, F_GETFL) | os.O_APPEND)
        yield stream


def _down(control: SwitchControl, docker: DockerOwner) -> None:
    container = docker.runtime_container()
    if container is not None:
        docker._invoke("rm", "-f", container["Id"])
    descriptor = relocation._safe_lock_file(control.root / RUNTIME_LOCK)
    with os.fdopen(descriptor, "rb"):
        for _ in range(40 if container else 1):
            try:
                flock(descriptor, LOCK_EX | LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.25)
        else:
            raise relocation.MaintenanceBusy("sandbox startup or teardown is still in progress; retry ./sc down")
        if docker.runtime_container() is not None:
            raise relocation.RelocationError("could not verify removal of the sandbox container")
        recover_brokers(control.root, broker_binding(docker), docker.instance_id, docker.container)
    if container is not None:
        print("→ sandbox stopped")


def main(argv: list[str]) -> int:
    if sys.platform != "darwin":
        sys.exit("Mac sandbox lifecycle runs on the Mac host")
    if len(argv) == 2 and argv[0] == "supervise":
        return _supervise(int(argv[1]))
    one_arg = len(argv) == 1 and argv[0] in {"binding", "preflight", "down", "backup", "pg-down", "pg-health"}
    pg_up = len(argv) == 2 and argv[0] == "pg-up"
    if not (one_arg or pg_up):
        sys.exit("Mac sandbox lifecycle expects binding, down, backup, pg-up, pg-down or pg-health")
    engine = Path(__file__).resolve().parents[1]
    try:
        with bound_owner(engine) as (control, docker):
            if argv[0] == "binding":
                print(docker.binding.context, docker.instance_id)
            elif argv[0] == "preflight":
                with sidecar_control(control, docker):
                    preflight(docker)
            elif argv[0] == "backup":
                print(f"Verified Mac archive at {backup_runtime(control, docker)}")
            elif argv[0] == "down":
                _down(control, docker)
                with sidecar_control(control, docker) as sidecar:
                    sidecar.down()
            else:
                with sidecar_control(control, docker) as sidecar:
                    if pg_up:
                        sidecar.up(argv[1])
                    elif argv[0] == "pg-down":
                        sidecar.down()
                    else:
                        return 0 if sidecar.ready() else 1
    except LIFECYCLE_ERRORS as exc:
        sys.exit(f"Mac sandbox: {exc}")
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    sys.exit(run_cli(main, sys.argv[1:]))
