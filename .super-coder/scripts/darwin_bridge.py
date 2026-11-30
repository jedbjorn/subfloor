"""Challenge the production Lima bridge without operator mounts or credentials."""
from __future__ import annotations

import json
import os
import secrets
import socket
import subprocess
from contextlib import ExitStack
from pathlib import Path

from darwin_docker_state import DockerOwner
from darwin_lima import REMEDY, Lima
from darwin_sidecar import SandboxSidecar
from state_relocation import RelocationError

BRIDGE_READY = b"bridge-isolated-and-https-ready"
PROBE = r"""
from concurrent.futures import ThreadPoolExecutor
from errno import ECONNREFUSED, EHOSTUNREACH, ENETUNREACH, ETIMEDOUT
from http.client import HTTPSConnection
import json
import socket
import sys

gateways, ports = json.loads(sys.argv[1])
addresses = set(gateways) | {"192.168.5.2", "fec0::2", "fe80::2"}
for alias in ("host.lima.internal", "host.docker.internal"):
    try:
        addresses.update(row[4][0] for row in socket.getaddrinfo(alias, 0, type=socket.SOCK_STREAM))
    except socket.gaierror as exc:
        if exc.errno not in (socket.EAI_NONAME, getattr(socket, "EAI_NODATA", socket.EAI_NONAME)):
            raise

def isolate(pair):
    address, port = pair
    targets = [address]
    if address.lower().startswith("fe80:") and "%" not in address:
        targets = [f"{address}%{name}" for _, name in socket.if_nameindex() if name != "lo"]
    for target in targets:
        try:
            with socket.create_connection((target, port), timeout=1.0):
                raise SystemExit(f"Mac loopback isolation failed at {target}:{port}")
        except TimeoutError:
            pass
        except OSError as exc:
            if exc.errno not in (ECONNREFUSED, EHOSTUNREACH, ENETUNREACH, ETIMEDOUT):
                raise

def https(host):
    socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    connection = HTTPSConnection(host, timeout=6)
    try:
        connection.request("GET", "/")
        if not 100 <= connection.getresponse().status <= 599:
            raise RuntimeError(f"invalid HTTPS response from {host}")
    finally:
        connection.close()

with ThreadPoolExecutor(max_workers=32) as pool:
    external = [pool.submit(https, host) for host in ("github.com", "api.anthropic.com", "api.openai.com", "chatgpt.com")]
    list(pool.map(isolate, [(address, port) for address in sorted(addresses) for port in ports]))
    for future in external:
        future.result()
print("bridge-isolated-and-https-ready")
"""


def _inspect_probe(docker: DockerOwner, name: str) -> str | None:
    names = docker._invoke("container", "ls", "-a", "--format", "{{.Names}}").decode().splitlines()
    if name not in names:
        return None
    entry, = json.loads(docker._invoke("container", "inspect", name))
    if (entry["Config"].get("Labels") or {}).get("io.subfloor.bridge-probe") != name:
        raise RelocationError("refusing to remove a foreign bridge probe")
    return entry["Id"]


def _challenge(docker: DockerOwner, network: dict, ports: set[int]) -> None:
    if any(type(port) is not int or not 0 < port < 65536 for port in ports):
        raise RelocationError("cannot identify this installation's loopback ports")
    gateways = [
        cfg["Gateway"] for cfg in network["IPAM"]["Config"] or () if cfg.get("Gateway")
    ]
    if not gateways:
        raise RelocationError("cannot identify the production bridge gateway")
    name = f"sc-bridge-probe-{secrets.token_hex(12)}"
    with ExitStack() as stack:
        canaries = set()
        for family, host in ((socket.AF_INET, "127.0.0.1"), (socket.AF_INET6, "::1")):
            listener = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
            listener.bind((host, 0))
            listener.listen()
            canaries.add(listener.getsockname()[1])
        try:
            output = docker._invoke(
                "run", "--rm", "--name", name, "--label", f"io.subfloor.bridge-probe={name}",
                "--pull", "never", "--network", network["Id"], "--read-only", "--cap-drop", "ALL",
                "--security-opt", "no-new-privileges", "--user", f"{os.getuid()}:{os.getgid()}",
                "--entrypoint", "python3", docker.binding.image, "-I", "-B", "-c", PROBE,
                json.dumps([gateways, sorted(ports | canaries)]), timeout=35,
            )
            if output.strip() != BRIDGE_READY:
                raise RelocationError("the bridge probe returned an inconclusive result")
        finally:
            probe = _inspect_probe(docker, name)
            if probe is not None:
                docker._invoke("container", "rm", "-f", probe)
                if _inspect_probe(docker, name) is not None:
                    raise RelocationError("could not verify removal of the disposable bridge probe")


def validate(docker: DockerOwner, ports: set[int], *, keep_network: bool = False) -> str:
    """Use the same bridge owner and driver as launch, even before first install."""
    try:
        provider = Lima.load(
            docker.binding.context, endpoint=docker.binding.endpoint, daemon=docker.binding.daemon,
        )
        provider.guard_mounts([str(docker.scripts.parent.parent)])
        bridge = SandboxSidecar(docker)
        existing = bridge._network()
        if existing is None:
            bridge.ensure_network()
        network = bridge._network()
        if network is None:
            raise RelocationError("production bridge unavailable")
        keep = False
        try:
            _challenge(docker, network, ports)
            current = bridge._network()
            if current is None or current["Id"] != network["Id"]:
                raise RelocationError("the production bridge changed during the challenge")
            keep = keep_network
        finally:
            if existing is None and not keep:
                docker._invoke("network", "rm", network["Id"])
        return network["Id"]
    except (RuntimeError, OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
        raise RelocationError(f"Darwin sandbox bridge refused: {exc}. {REMEDY}.") from exc


def installation_ports(config: dict, *, checkout: Path) -> set[int]:
    """Challenge the actual assigned ports and the prospective engine-ops port."""
    import ports

    result = {config["port"], config["dev_port"]}
    stored = config.get("engine_ops_port")
    if type(stored) is int:
        result.add(stored)
    from sandbox_devkit import engine_ops_state_dir

    path = engine_ops_state_dir(checkout) / "config.json"
    try:
        pinned = json.loads(path.read_text())["port"]
    except FileNotFoundError:
        result.add(ports._allocate_engine_ops_port(checkout, config))
    else:
        result.add(pinned)
    return result
