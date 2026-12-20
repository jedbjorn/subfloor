"""Native macOS supervision for the review API and host-side brokers."""
from __future__ import annotations

import argparse
import errno
import fcntl
import hashlib
import json
import os
import plistlib
import pwd
import re
import socket
import stat
import struct
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

import ports

ENGINE = Path(__file__).resolve().parents[1]
ROOT = ENGINE.parent
LAUNCHCTL = "/bin/launchctl"
LSOF = "/usr/sbin/lsof"
SCRIPTS = {
    "review": "server.py",
    "engine-ops": "engine_ops_service.py",
    "ts-broker": "ts_broker.py",
    "pm2-broker": "pm2_broker.py",
    "db-broker": "db_broker.py",
}
BROKERS = ("ts-broker", "pm2-broker", "db-broker")
ENV_KEYS = (
    "HOME", "PATH", "XDG_STATE_HOME", "XDG_CONFIG_HOME", "SSH_AUTH_SOCK", "PM2_HOME",
    "TMPDIR", "TMP", "TEMP", "SC_MANAGED_SCRATCH", "PYTEST_DEBUG_TEMPROOT",
    "SC_CHAT_COMPACT_WINDOW_CLAUDE", "SC_CHAT_COMPACT_WINDOW_CODEX",
    "SC_CHAT_COLD_RETURN_TOKENS", "SC_CHAT_COLD_RETURN_MINUTES",
)
# How long a started job may take to answer its health route. A process that
# launchd reports as exited ends the wait at once, so only one that is still
# coming up uses this. A first start after install has been seen to need more
# than ten seconds.
READY_SECONDS = 60.0
READY_POLL_SECONDS = 0.25


class ServiceError(RuntimeError):
    pass


def command(*argv: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, check=False, timeout=10)


def domain() -> str:
    return f"gui/{os.geteuid()}"


def require_login() -> None:
    if command(LAUNCHCTL, "print", domain()).returncode:
        raise ServiceError(
            f"launchd login domain {domain()} is unavailable. "
            "Sign into the macOS desktop as this user, then retry from a terminal."
        )


def label_for(kind: str) -> str:
    checkout = hashlib.sha256(os.fsencode(ROOT)).hexdigest()[:24]
    return f"com.subfloor.{checkout}.{kind}"


def persistent_path(kind: str) -> Path:
    # launchd scans the account's real home at GUI login, regardless of HOME
    # or XDG overrides in the invoking shell.
    home = Path(pwd.getpwuid(os.geteuid()).pw_dir)
    return home / "Library" / "LaunchAgents" / f"{label_for(kind)}.plist"


def engine_ops_module():
    sys.path.insert(0, str(ENGINE / "api"))
    import engine_ops

    return engine_ops


def reachable(address: int | Path) -> socket.socket | None:
    connection = socket.socket(socket.AF_INET if isinstance(address, int) else socket.AF_UNIX)
    connection.settimeout(0.5)
    try:
        connection.connect(("127.0.0.1", address) if isinstance(address, int) else str(address))
    except OSError as exc:
        connection.close()
        if exc.errno in (errno.ENOENT, errno.ECONNREFUSED):
            return None
        raise
    return connection


def listener(address: int | Path) -> bool:
    connection = reachable(address)
    if connection is None:
        return False
    connection.close()
    return True


def owns_listener(address: int | Path, pid: int) -> bool:
    if isinstance(address, int):
        result = command(LSOF, "-nP", "-a", "-p", str(pid),
                         f"-iTCP@127.0.0.1:{address}", "-sTCP:LISTEN", "-Fp")
        return result.returncode == 0 and f"p{pid}" in result.stdout.splitlines()
    connection = reachable(address)
    if connection is None:
        return False
    # Darwin's SOL_LOCAL / LOCAL_PEERPID return the kernel-identified peer of
    # this Unix connection. No pidfile or process-name match is sufficient.
    with connection:
        peer = connection.getsockopt(0, 2, struct.calcsize("i"))
        return struct.unpack("i", peer)[0] == pid


def write_plist(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        tmp = Path(stream.name)
        try:
            plistlib.dump(data, stream)
            stream.flush()
            os.fsync(stream.fileno())
            os.replace(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


class Job:
    def __init__(self, kind: str):
        self.kind = kind
        self.label = label_for(kind)
        self.target = f"{domain()}/{self.label}"
        self.run = ENGINE / "run"
        self.transient = self.run / f"{self.label}.plist"
        self.persistent = persistent_path(kind)
        self.script = str(ENGINE / "api" / SCRIPTS[kind])
        self.log = self.run / ("server.log" if kind == "review" else f"{kind}.log")
        # What launchd last said about the job's process, for the report of a
        # start that did not become ready: {"state", "runs", "exit"}.
        self.reported: dict[str, str] = {}

    def definition(self, path: Path) -> dict | None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return None
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ServiceError(f"refusing to change an unowned launchd definition at {path}")
        with path.open("rb") as stream:
            data = plistlib.load(stream)
        if (not isinstance(data, dict) or data.get("Label") != self.label or
                not isinstance(data.get("ProgramArguments"), list) or
                data.get("ProgramArguments", [])[1:2] != [self.script] or
                data.get("WorkingDirectory") != str(ROOT)):
            raise ServiceError(f"refusing to change an unowned launchd definition at {path}")
        return data

    def loaded(self) -> tuple[Path, int | None] | None:
        result = command(LAUNCHCTL, "print", self.target)
        self.reported = {}
        if result.returncode:
            if result.returncode == 113 and "Could not find service" in result.stderr:
                return None
            require_login()
            raise ServiceError(f"cannot inspect {self.target}: {result.stderr.strip()}")
        found = re.search(r"^\s*path = (.+)$", result.stdout, re.MULTILINE)
        path = Path(found[1]) if found else None
        if path is None or path not in (self.transient, self.persistent):
            raise ServiceError(f"launchd label {self.target} is already occupied by another job")
        if self.definition(path) is None:
            raise ServiceError(
                f"launchd job {self.target} is still loaded with a missing definition at {path}. "
                "Restore the original plist, or verify and unload the job in launchd, then retry."
            )
        pid = re.search(r"^\s*pid = (\d+)$", result.stdout, re.MULTILINE)
        for key, name in (("state", "state"), ("runs", "runs"), ("exit", "last exit code")):
            value = re.search(rf"^\s*{name} = (.+)$", result.stdout, re.MULTILINE)
            if value:
                self.reported[key] = value[1].strip()
        return path, int(pid[1]) if pid else None

    @contextmanager
    def locked(self):
        if self.run.resolve() != self.run:
            raise ServiceError(f"unsafe launchd runtime path: {self.run}")
        self.run.mkdir(parents=True, exist_ok=True)
        lock = os.open(self.run / "launchd.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        with os.fdopen(lock, "w"):
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield

    def endpoint(self) -> tuple[int | Path, str]:
        if self.kind == "review":
            engine_ops = engine_ops_module()
            # The review API uses the engine-ops port in its CSP. The service
            # stays optional for terminal use if its private state is blocked.
            try:
                engine_ops.ensure_config()
            except engine_ops.StateError:
                pass
            return ports.resolve(persist=True)["port"], "/api/health"
        if self.kind == "engine-ops":
            engine_ops = engine_ops_module()
            try:
                self.log = engine_ops.private_dir() / engine_ops.SERVICE_LOG_NAME
                return engine_ops.ensure_config()["port"], "/health"
            except engine_ops.StateError as exc:
                raise ServiceError(str(exc)) from exc
        sock = self.run / f"{self.kind}.sock"
        if len(os.fsencode(sock)) >= 104:
            raise ServiceError(f"Unix socket path is too long for macOS: {sock}. Use a shorter checkout path.")
        return sock, "/health"

    def healthy(self, address: int | Path, route: str, pid: int) -> bool:
        return owns_listener(address, pid) and self.answers(address, route)

    def answers(self, address: int | Path, route: str) -> bool:
        args = ["/usr/bin/curl", "-fsS", "--max-time", "1"]
        if isinstance(address, int):
            target = f"http://127.0.0.1:{address}{route}"
        else:
            args += ["--unix-socket", str(address)]
            target = f"http://localhost{route}"
        result = command(*args, target)
        if result.returncode:
            return False
        if isinstance(address, Path):
            payload = json.loads(result.stdout)
            return isinstance(payload, dict) and payload.get("ok") is True
        return True

    def bootstrap(self, path: Path) -> None:
        result = command(LAUNCHCTL, "bootstrap", domain(), str(path))
        if result.returncode:
            raise ServiceError(f"cannot bootstrap {self.target}: {result.stderr.strip()}")

    def bootout(self) -> None:
        result = command(LAUNCHCTL, "bootout", self.target)
        if result.returncode and self.loaded() is not None:
            raise ServiceError(f"cannot boot out {self.target}: {result.stderr.strip()}")
        for _ in range(40):
            if self.loaded() is None:
                return
            time.sleep(0.25)
        raise ServiceError(f"{self.target} did not unload")

    def start(self, python: str, *, persist: bool = False, restart: bool = False) -> None:
        require_login()
        with self.locked():
            self._start(python, persist=persist, restart=restart)

    def _start(self, python: str, *, persist: bool, restart: bool) -> None:
        existing = self.loaded()
        installed = self.definition(self.persistent)
        address, route = self.endpoint()
        use_persistent = persist or installed is not None
        path = self.persistent if use_persistent else self.transient
        previous = installed if use_persistent else self.definition(path)
        if (existing and not persist and not restart and existing[1]
                and self.healthy(address, route, existing[1])):
            print(f"→ {self.kind} already serving {address} (launchd, pid {existing[1]})")
            return
        if listener(address) and (not existing or not existing[1] or
                                  not owns_listener(address, existing[1])):
            endpoint = f"127.0.0.1:{address}" if isinstance(address, int) else address
            raise ServiceError(f"{endpoint} is already occupied by another listener")
        # Keep a persistent broker's operator-selected environment on ordinary
        # launches. An explicit install refreshes it and the interpreter.
        data = installed if installed and not persist else self.plist(python, address, use_persistent)
        if existing:
            self.bootout()
        changed = data != previous
        try:
            if changed:
                write_plist(path, data)
            self.bootstrap(path)
            pid = self.await_ready(address, route)
            if path != self.transient and self.definition(self.transient):
                self.transient.unlink()
            print(f"→ {self.kind} ready at {address} (launchd, pid {pid}) · log {self.log}")
        except (OSError, ValueError, ServiceError, subprocess.SubprocessError):
            loaded = self.loaded()
            if loaded and loaded[0] == path:
                self.bootout()
            if changed:
                if previous is None:
                    path.unlink(missing_ok=True)
                else:
                    write_plist(path, previous)
            if existing:
                self.bootstrap(existing[0])
            raise

    def await_ready(self, address: int | Path, route: str) -> int:
        """The pid that owns the endpoint and answers its health route.

        Raises once launchd reports that the process exited, or when
        READY_SECONDS pass. The error says how far the start got, because the
        caller boots the job out and launchd's own record goes with it.
        """
        endpoint = f"127.0.0.1:{address}" if isinstance(address, int) else address
        deadline = time.monotonic() + READY_SECONDS
        seen = None
        while True:
            loaded = self.loaded()
            pid = loaded[1] if loaded else None
            exited = self.reported.get("exit", "(never exited)") != "(never exited)"
            if pid:
                seen = pid
                listening = owns_listener(address, pid)
                if listening and self.answers(address, route):
                    return pid
                reason = (
                    f"pid {pid} is listening on {endpoint} but did not answer {route}"
                    if listening else
                    f"pid {pid} is running but is not listening on {endpoint}")
            elif loaded is None:
                reason = "launchd does not list the job"
            elif seen or (exited and self.reported.get("runs", "0") != "0"):
                # launchd does not start a failed process again soon enough to
                # be worth the wait, and a KeepAlive job that exits during
                # startup is not ready either.
                raise ServiceError(
                    f"{self.kind} did not become ready: its process exited before "
                    f"answering on {endpoint}{self.launchd_said()}; {self.log_hint()}")
            else:
                reason = "launchd has not started its process"
            if time.monotonic() >= deadline:
                raise ServiceError(
                    f"{self.kind} did not become ready in {READY_SECONDS:g}s: "
                    f"{reason}{self.launchd_said()}; {self.log_hint()}")
            time.sleep(READY_POLL_SECONDS)

    def launchd_said(self) -> str:
        said = ", ".join(f"{name} {self.reported[key]}" for key, name in (
            ("state", "state"), ("exit", "last exit code")) if key in self.reported)
        return f" (launchd: {said})" if said else ""

    def log_hint(self) -> str:
        try:
            size = self.log.stat().st_size
        except OSError:
            return f"it wrote no log at {self.log}"
        return f"its log {self.log} is empty" if not size else f"see {self.log}"

    def plist(self, python: str, address: int | Path, persist: bool) -> dict:
        args = [os.path.abspath(python), self.script]
        env = {key: os.environ[key] for key in ENV_KEYS if key in os.environ}
        env.update(PYTHONUNBUFFERED="1", SC_PYTHON=args[0])
        if self.kind == "review":
            env["SC_BIND"] = "127.0.0.1"
            args.extend(("--port", str(address)))
        if self.kind == "db-broker" and "SC_RO_ENVFILE" in os.environ:
            env["SC_RO_ENVFILE"] = os.path.abspath(os.environ["SC_RO_ENVFILE"])
        data = {
            "Label": self.label, "ProgramArguments": args, "WorkingDirectory": str(ROOT),
            "RunAtLoad": True, "EnvironmentVariables": env,
            "StandardOutPath": str(self.log), "StandardErrorPath": str(self.log),
        }
        if persist:
            data["KeepAlive"] = {"SuccessfulExit": False}
        return data

    def stop(self, *, uninstall: bool = False, preserve_persistent: bool = False) -> bool:
        with self.locked():
            transient = self.definition(self.transient)
            persistent = self.definition(self.persistent)
            loaded = self.loaded()
            if preserve_persistent and persistent and loaded and loaded[0] == self.persistent:
                return False
            if loaded:
                self.bootout()
                print(f"→ {self.kind} stopped (launchd)")
            if transient:
                self.transient.unlink()
            if uninstall and persistent:
                self.persistent.unlink()
                print(f"→ {self.kind} LaunchAgent removed")
            return loaded is not None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("service", choices=SCRIPTS)
    parser.add_argument("action", choices=("preflight", "up", "down", "install", "uninstall", "restart"))
    parser.add_argument("python", nargs="?", default=sys.executable)
    args = parser.parse_args()
    try:
        job = Job(args.service)
        if args.action == "preflight":
            require_login()
        elif args.action in ("up", "install", "restart"):
            job.start(args.python, persist=args.action == "install", restart=args.action == "restart")
        else:
            job.stop(uninstall=args.action == "uninstall",
                     preserve_persistent=args.action == "down" and args.service != "db-broker")
    except (OSError, ValueError, ServiceError, subprocess.SubprocessError) as exc:
        print(f"✗ {args.service}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main))
