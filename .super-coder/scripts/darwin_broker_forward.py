"""Own the Darwin sandbox's private broker endpoints for one container lifetime."""
from __future__ import annotations

import json
import os
import secrets
import select
import signal
import stat
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

if __name__ == "__main__" and sys.flags.isolated:
    # The worker is started with -I -S from the enrolled release.
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import instance_state
import process_identity
from broker_client_socket import DARWIN_ENDPOINTS, DARWIN_MARKER
from darwin_broker_endpoint import (
    BROKERS,
    LEASE_ID,
    VM_NAME,
    VM_ROOT,
    endpoint,
    ssh_arguments,
)
from darwin_lima import ENROLL, Lima, _private_dir
from state_relocation import RelocationError, _atomic_write_json

RECORD = "broker-lease.json"
ERRORS = (OSError, ValueError, RuntimeError, subprocess.SubprocessError)
START_TIMEOUT = 55


def host_socket_root() -> Path:
    return Path("/private/tmp") / f"subfloor-brokers-{os.geteuid()}"


def broker_binding(docker) -> dict:
    return {name: getattr(docker.binding, name) for name in ("context", "endpoint", "daemon")}


def verify_mounts(command, source: str | None) -> None:
    from sandbox_devkit import bind_mounts, run_options

    selected = []
    for path, readonly, target in bind_mounts(command):
        target = Path(target)
        if target == DARWIN_ENDPOINTS:
            selected.append((path, readonly))
            continue
        if target.is_relative_to(DARWIN_ENDPOINTS) or DARWIN_ENDPOINTS.is_relative_to(target):
            raise RelocationError(f"sandbox mount overlaps the reserved broker target: {target}")
        vm = Path(VM_ROOT)
        if vm.is_relative_to(path) or (Path(path).is_relative_to(vm) and
                                      VM_NAME.fullmatch(Path(path).relative_to(vm).parts[0])):
            raise RelocationError("sandbox mounts cannot reach a private Lima endpoint directory")
    if source is not None and (Path(source).parent != Path(VM_ROOT) or not VM_NAME.fullmatch(Path(source).name)):
        raise RelocationError("invalid Darwin broker endpoint mount source")
    if selected != ([(source, True)] if source else []):
        raise RelocationError("the sandbox does not have the exact lease's read-only broker mount")
    for option, value in run_options(command):
        if option == "-e" and value.partition("=")[0] == DARWIN_MARKER and value != f"{DARWIN_MARKER}=1":
            raise RelocationError("the Mac sandbox broker socket selector was overwritten")


def _bound_provider(binding: dict) -> Lima:
    return Lima.load(binding["context"], endpoint=binding["endpoint"], daemon=binding["daemon"])


def _process(pid: int) -> dict:
    ticks = process_identity.start_ticks(pid)
    if ticks is None:
        raise RelocationError("cannot determine the Darwin broker process identity")
    return {"pid": pid, "ticks": ticks, "argv": process_identity.cmdline(pid)}


def _live(process: dict) -> bool:
    pid = process["pid"]
    if process_identity.start_ticks(pid) != process["ticks"]:
        return False
    if process_identity.cmdline(pid) != process["argv"]:
        raise RelocationError("the Darwin broker lease process changed its executable arguments")
    return True


def _stop_recorded(process: dict) -> None:
    for sig in (signal.SIGTERM, signal.SIGKILL):
        if not _live(process):
            return
        process_identity.signal_darwin(process["pid"], process["ticks"], sig)
        until = time.monotonic() + 3
        while time.monotonic() < until:
            if not _live(process):
                return
            time.sleep(0.1)
    raise RelocationError("could not stop the Darwin broker forward process")


def recover(root: Path, binding: dict, instance_id: str, container: str) -> None:
    """Revoke a disconnected lease before reusing or removing the instance."""
    path = root / RECORD
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(descriptor, "r", encoding="utf-8") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != 0o600:
            raise RelocationError("the Darwin broker recovery record must be an owner-only file")
        record = json.load(stream)
    if (
        not isinstance(record, dict) or record.get("binding") != binding or record.get("instance_id") != instance_id
        or record.get("container") != container or not LEASE_ID.fullmatch(record.get("token", ""))
    ):
        raise RelocationError("the Darwin broker recovery record does not match this installation")
    same_boot = record["mac_boot"] == process_identity.boot_id()
    worker = record.get("worker")
    if same_boot and worker and _live(worker):
        # Closing the supervisor's pipe is the normal revocation path. Give
        # the worker time to finish before attempting recovery from its record.
        until = time.monotonic() + 20
        while time.monotonic() < until:
            time.sleep(0.1)
            if not path.exists():
                return
            if not _live(worker):
                return recover(root, binding, instance_id, container)
        raise RelocationError("the previous Darwin broker lease is still finishing; retry ./sc down")
    forward = record.get("forward")
    if same_boot and forward:
        _stop_recorded(forward)
    _remove_host_sockets(record, os.geteuid())
    if "vm" in record:
        provider = _bound_provider(binding)
        endpoint(provider, "release", record["token"], record["vm"], record["services"])
    path.unlink(missing_ok=True)


def _remove_host_sockets(record: dict, uid: int) -> None:
    directory = host_socket_root() / record["host"][0]
    if directory.parent != host_socket_root() or not directory.name.startswith("lease-"):
        raise RelocationError("unsafe Darwin host broker directory in the recovery record")
    if not directory.exists() and not directory.is_symlink():
        return
    instance_state._ensure_owned_directory(directory, "host broker endpoints", uid, create=False)
    inode = directory.stat().st_ino
    if inode != record["host"][1]:
        raise RelocationError("the Darwin host broker endpoint directory changed")
    expected = {f"{kind}-broker.{suffix}" for kind in record["services"] for suffix in ("sock", "lock")}
    for child in directory.iterdir():
        info = child.lstat()
        if child.name not in expected or child.is_symlink() or info.st_uid != uid:
            raise RelocationError("unexpected file in the private Darwin broker endpoint directory")
        child.unlink()
    directory.rmdir()


def _stop_child(child: subprocess.Popen) -> None:
    if child.poll() is None:
        child.terminate()
        try:
            child.wait(timeout=3)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=3)


def _unavailable(services, detail: str) -> RelocationError:
    return RelocationError("\n".join(
        f"{service}-broker: Mac sandbox forwarding unavailable: {detail}. Use {ENROLL} "
        f"or run ./sc {service}-broker-up and the broker client in a Mac host terminal."
        for service in services
    ))


def _run_worker(configuration: dict) -> None:
    from darwin_broker_listener import listeners, prepare_imports

    prepare_imports(Path(__file__).resolve().parents[1], configuration)
    binding = configuration["binding"]
    provider = _bound_provider(binding)
    root = host_socket_root()
    instance_state._ensure_owned_directory(root, "host broker sockets", provider.uid, create=True)
    directory = Path(tempfile.mkdtemp(prefix="lease-", dir=root))
    journal = Path(configuration["journal"])
    token = secrets.token_hex(16)
    services = configuration["services"]
    record = {
        "instance_id": configuration["instance_id"], "container": configuration["container"],
        "binding": binding, "mac_boot": process_identity.boot_id(), "token": token,
        "host": [directory.name, directory.stat().st_ino], "services": services,
    }
    try:
        record["worker"] = _process(os.getpid())
        _atomic_write_json(journal, record)
        with ExitStack() as stack:
            sockets = listeners(directory, services, stack)
            record["vm"] = json.loads(endpoint(provider, "acquire", token))
            _atomic_write_json(journal, record)
            source = str(Path(VM_ROOT) / record["vm"][0])
            pairs = [argument for path in sockets for argument in ("-R", f"{source}/{path.name}:{path}")]
            forward = subprocess.Popen(
                [*ssh_arguments(provider), "-N", "-T", *pairs, f"lima-{provider.instance}"],
                stdin=subprocess.DEVNULL,
            )
            stack.callback(_stop_child, forward)
            record["forward"] = _process(forward.pid)
            _atomic_write_json(journal, record)
            until = time.monotonic() + 12
            while True:
                if forward.poll() is not None:
                    raise RelocationError("the Lima broker forward exited during startup")
                try:
                    endpoint(_bound_provider(binding), "verify", token, record["vm"], services)
                    break
                except RelocationError:
                    if time.monotonic() >= until:
                        raise
                    time.sleep(0.2)
            print(json.dumps({"source": source}), flush=True)
            while forward.poll() is None:
                if select.select([sys.stdin.buffer], [], [], 0.5)[0]:
                    break
            else:
                print("Darwin broker forwarding lost its Lima connection; run ./sc down and relaunch.",
                      file=sys.stderr, flush=True)
    finally:
        # Local access is revoked even if the provider is temporarily offline.
        _remove_host_sockets(record, provider.uid)
        if "vm" in record:
            endpoint(_bound_provider(binding), "release", token, record["vm"], services)
        journal.unlink(missing_ok=True)


@contextmanager
def lease(control, docker, arguments, *, user: str, uid: str | int):
    import broker_policy
    import sandbox_devkit
    from darwin_broker_code import entry
    from darwin_broker_listener import guard_paths

    binding = broker_binding(docker)
    recover(control.root, binding, docker.instance_id, docker.container)
    blocks = {service: broker_policy.read(service) for service in BROKERS}
    services = [service for service, block in blocks.items() if block]
    if not services:
        yield None
        return
    source_arguments = sandbox_devkit.expand_home_mounts(arguments, container_home=Path("/home") / user)
    sources = sandbox_devkit.bind_sources(
        ["docker", "run", *(part for part in source_arguments if part != sandbox_devkit.MOUNT_MARKER)]
    )
    journal = control.root / RECORD
    private_policy = broker_policy.store_path()
    try:
        provider = _bound_provider(binding)
        if str(uid) != str(provider.uid):
            raise RelocationError("Mac sandbox UID does not match the enrolled Lima owner")
        script = entry(_private_dir())
        python = Path(sys.executable)
        if "db" in services:
            from db_broker_runtime import PSYCOPG_VERSION

            data = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local/share")
            version = ".".join(map(str, sys.version_info[:3]))
            default = data / f"subfloor/db-broker-venvs/python-{version}-psycopg-{PSYCOPG_VERSION}/bin/python"
            python = Path(blocks["db"].get("broker_python") or default)
            if not python.is_file():
                raise RelocationError("prepare the host database broker interpreter with ./sc db-init")
        python_home = python.parent.parent
        venv = python_home / "pyvenv.cfg"
        protected = [script.parents[2], python, python_home, python.resolve(strict=True).parent.parent,
                     sys.base_prefix,
                     control.root, private_policy, host_socket_root()]
        guard_paths(protected, sources)
        if venv.exists():
            guard_paths([venv], sources)
            for line in venv.read_text().splitlines():
                key, separator, value = line.partition("=")
                if separator and key.strip().lower() == "home":
                    guard_paths([Path(value.strip()).parent, value.strip()], sources)
        configuration = {
            "services": services, "binding": binding, "policy": str(private_policy),
            "mounts": sources, "journal": str(journal), "instance_id": docker.instance_id,
            "container": docker.container, "checkout_name": docker.scripts.parent.parent.name,
        }
        child = subprocess.Popen(
            [str(python), "-I", "-S", "-B", str(script), "worker"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, cwd=script.parent,
        )
    except ERRORS as exc:
        raise _unavailable(services, str(exc)) from exc
    try:
        assert child.stdin is not None and child.stdout is not None
        child.stdin.write(json.dumps(configuration).encode() + b"\n")
        child.stdin.flush()
        if not select.select([child.stdout], [], [], START_TIMEOUT)[0]:
            raise _unavailable(services, "startup timed out")
        line = child.stdout.readline()
        if not line:
            raise _unavailable(services, "the worker exited; see the Mac sandbox runtime log")
        yield json.loads(line)["source"]
    finally:
        try:
            child.stdin.close()
        except BrokenPipeError:
            pass
        child.stdout.close()
        try:
            child.wait(timeout=22)
        except subprocess.TimeoutExpired:
            _stop_child(child)


def main(argv: list[str]) -> int:
    if sys.platform != "darwin" or argv != ["worker"] or os.environ.get("SC_SANDBOX"):
        sys.exit("the Darwin forwarding worker only runs on the Mac host")
    _run_worker(json.loads(sys.stdin.buffer.readline()))
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    sys.exit(run_cli(main, sys.argv[1:]))
