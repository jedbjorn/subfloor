"""Own the application-only Postgres sidecar and bridge of one Mac sandbox."""
from __future__ import annotations

import json
from pathlib import Path

import state_relocation as relocation
from darwin_docker_state import LABEL, DockerOwner, _mount

POSTGRES_IMAGE = "postgres:17"
POSTGRES_DATA = Path("/var/lib/postgresql/data")
RESOURCE_LABEL = "io.subfloor.resource-kind"


class SandboxSidecar:
    def __init__(self, docker: DockerOwner):
        self.docker = docker
        self.network = docker.network
        self.container = f"sc-pg-{docker.instance_id}"
        self.volume = f"{self.container}-data"

    def _inspect(self, resource: str, name: str) -> dict | None:
        listing = ("-a",) if resource == "container" else ()
        name_format = "{{.Names}}" if resource == "container" else "{{.Name}}"
        names = self.docker._invoke(resource, "ls", *listing, "--format", name_format)
        if name not in names.decode().splitlines():
            return None
        item, = json.loads(self.docker._invoke(resource, "inspect", name))
        return item

    def _verify_labels(self, labels: dict | None, kind: str) -> None:
        labels = labels or {}
        if labels.get(LABEL) != self.docker.instance_id or labels.get(RESOURCE_LABEL) != kind:
            raise relocation.RelocationError(f"refusing foreign Docker {kind} at this installation's name")

    def _label_args(self, kind: str) -> tuple[str, ...]:
        return "--label", f"{LABEL}={self.docker.instance_id}", "--label", f"{RESOURCE_LABEL}={kind}"

    def _network(self) -> dict | None:
        item = self._inspect("network", self.network)
        if item is not None:
            self._verify_labels(item.get("Labels"), "sandbox-network")
            if (item.get("Name"), item.get("Driver"), item.get("Scope")) != (self.network, "bridge", "local"):
                raise relocation.RelocationError("sandbox network must be the bound local Docker bridge")
        return item

    def ensure_network(self) -> None:
        if self._network() is None:
            self.docker._invoke("network", "create", "--driver", "bridge", *self._label_args("sandbox-network"), self.network)
            if self._network() is None:
                raise relocation.RelocationError("could not verify this installation's sandbox bridge")

    def _volume(self) -> dict | None:
        item = self._inspect("volume", self.volume)
        if item is not None:
            self._verify_labels(item.get("Labels"), "postgres-data")
            if (item.get("Name"), item.get("Driver"), item.get("Scope"), bool(item.get("Options"))) != (
                self.volume, "local", "local", False,
            ):
                raise relocation.RelocationError("Postgres data must use this installation's local volume")
        return item

    def _container(self) -> dict | None:
        item = self._inspect("container", self.container)
        if item is None:
            return None
        self._verify_labels(item["Config"].get("Labels"), "postgres-sidecar")
        host = item["HostConfig"]
        mounts = [mount for mount in item["Mounts"] if mount.get("Destination") == str(POSTGRES_DATA)]
        if (
            item.get("Name") != f"/{self.container}" or item["Config"].get("Image") != POSTGRES_IMAGE
            or host.get("PublishAllPorts") or host.get("PortBindings")
            or set(item["NetworkSettings"]["Networks"]) != {self.network}
            or len(mounts) != 1 or (mounts[0].get("Type"), mounts[0].get("Name")) != ("volume", self.volume)
        ):
            raise relocation.RelocationError("refusing Postgres with unexpected network, host ports or data mount")
        return item

    def up(self, shm_size: str) -> None:
        current = self._container()
        self.ensure_network()
        if self._volume() is None:
            self.docker._invoke("volume", "create", "--driver", "local", *self._label_args("postgres-data"), self.volume)
            if self._volume() is None:
                raise relocation.RelocationError("could not verify this installation's Postgres volume")
        if current is None:
            self.docker._invoke(
                "run", "-d", "--name", self.container, *self._label_args("postgres-sidecar"),
                "--network", self.network, "--restart", "no", "--shm-size", shm_size,
                "-e", "POSTGRES_USER=sc", "-e", "POSTGRES_PASSWORD=sc", "-e", "POSTGRES_DB=sc",
                "--mount", _mount("volume", self.volume, POSTGRES_DATA), POSTGRES_IMAGE, timeout=180,
            )
        elif not current["State"]["Running"]:
            self.docker._invoke("start", current["Id"])
        started = self._container()
        if not started or not started["State"]["Running"]:
            raise relocation.RelocationError("Postgres did not start; inspect this installation's sidecar logs")
        print(f"→ pg 17 up ({self.container} on {self.network})")

    def ready(self) -> bool:
        current = self._container()
        if not current or not current["State"]["Running"]:
            return False
        self.docker._invoke("exec", current["Id"], "pg_isready", "-U", "sc", "-d", "sc")
        return True

    def down(self) -> None:
        network = self._network()
        current = self._container()
        if current:
            self.docker._invoke("rm", "-f", current["Id"])
            if self._container() is not None:
                raise relocation.RelocationError("could not verify removal of this installation's Postgres container")
            print(f"→ pg stopped (volume {self.volume} retained)")
            network = self._network()
        if network and not network.get("Containers"):
            self.docker._invoke("network", "rm", network["Id"])
            if self._network() is not None:
                raise relocation.RelocationError("could not verify removal of this installation's sandbox bridge")

    def require_stopped(self) -> None:
        if self._container() is not None:
            raise relocation.MaintenanceBusy("the private Postgres sidecar is present; run ./sc pg-down before switching owners")
