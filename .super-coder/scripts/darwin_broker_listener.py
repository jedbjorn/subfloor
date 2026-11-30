"""Host-only HTTP listeners used by the Darwin sandbox lease."""
from __future__ import annotations

import os
import shutil
import socket
import sys
import sysconfig
from contextlib import ExitStack
from pathlib import Path
from threading import Thread

import broker_policy
from broker_socket import UnixHTTPServer
from darwin_lima import _same_or_nested
from state_relocation import RelocationError

# Darwin's sys/un.h defines SOL_LOCAL as 0 and LOCAL_PEERPID as 2.
SOL_LOCAL = 0
LOCAL_PEERPID = 2

ROUTES = {
    "ts": {("GET", "/health"), ("GET", "/status"), ("POST", "/exec")},
    "pm2": {("GET", "/health"), ("GET", "/status"), ("GET", "/app-health"),
            ("POST", "/logs"), ("POST", "/restart"), ("POST", "/start"), ("POST", "/stop")},
    "db": {("GET", "/health"), ("POST", "/query")},
}


def guard_paths(paths, mounts) -> None:
    for pathname in paths:
        path = Path(pathname)
        if not path.is_absolute() or any(
            _same_or_nested(path.resolve(), Path(source).resolve()) for source in mounts
        ):
            raise RelocationError(f"Darwin broker code or configuration overlaps a sandbox mount: {path}")


def prepare_policy(configuration: dict) -> None:
    """Pin file paths to this instance and check policy updates against the mounts."""
    mounts = configuration["mounts"]
    private = Path(configuration["policy"])
    original = broker_policy.read
    broker_policy.STORE = private
    import dbq

    dbq.RUN_DIR = private.parent
    os.environ.setdefault("SC_RO_ENVFILE", str(
        Path.home() / ".config" / configuration["checkout_name"] / "db-broker.env"
    ))
    guard_paths([private, os.environ["SC_RO_ENVFILE"]], mounts)

    def read(service: str) -> dict | None:
        if service not in configuration["services"]:
            return None
        block = original(service)
        if not block:
            return block
        paths = [value for key in broker_policy.PATH_FIELDS if (value := block.get(key))
                 and key not in broker_policy.EXECUTABLE_FIELDS]
        if service in ("ts", "pm2"):
            key = "tailscale_bin" if service == "ts" else "pm2_bin"
            binary = shutil.which(block.get(key) or key.removesuffix("_bin"))
            if binary is None:
                raise broker_policy.PolicyUnavailable(f"configured {service} binary was not found on the host")
            block = {**block, key: binary}
            paths.append(binary)
        guard_paths(paths, mounts)
        return block

    broker_policy.read = read


def prepare_imports(engine: Path, configuration: dict) -> None:
    # Run in -I -S. Install only the paths needed for the pinned broker modules
    # and the selected Python environment, without executing site .pth files.
    mounts = configuration["mounts"]
    site = sysconfig.get_path("platlib")
    guard_paths([engine, sys.executable, sys.base_prefix, sys.prefix, site, *sys.path], mounts)
    sys.path.append(site)
    sys.path.insert(0, str(engine / "api"))
    guard_paths(os.get_exec_path(), mounts)
    prepare_policy(configuration)


def _forwarded_handler(base, routes):
    class ForwardedCaller(base):
        def setup(self):
            self.request.settimeout(10)
            super().setup()

        def parse_request(self):
            if not super().parse_request():
                return False
            self.close_connection = True
            if (self.command, self.path) not in routes:
                self._send(403, {"ok": False, "error": "operation_not_forwarded"})
                return False
            length = self.headers.get("Content-Length", "0")
            if (not length.isascii() or not length.isdecimal() or len(length) > 7
                    or int(length) > 1048576 or self.headers.get("Transfer-Encoding")):
                self._send(400, {"ok": False, "error": "invalid_broker_request_body"})
                return False
            return True

    return ForwardedCaller


def listeners(directory: Path, services: list[str], stack: ExitStack) -> list[Path]:
    from db_broker import Handler as db
    from pm2_broker import Handler as pm2
    from ts_broker import Handler as ts

    handlers = {"ts": ts, "pm2": pm2, "db": db}
    paths = []
    for service in services:
        path = directory / f"{service}-broker.sock"
        server = UnixHTTPServer(str(path), _forwarded_handler(handlers[service], ROUTES[service]))
        stack.callback(server.server_close)
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True)
        thread.start()
        stack.callback(server.shutdown)
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
            client.settimeout(1)
            client.connect(str(path))
            if client.getsockopt(SOL_LOCAL, LOCAL_PEERPID) != os.getpid():
                raise RelocationError(f"kernel peer does not match the Darwin {service} broker service")
        paths.append(path)
    return paths
