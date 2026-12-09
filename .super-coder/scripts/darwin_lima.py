"""The operator-enrolled Lima provider, shared by the bridge and broker guards."""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from dataclasses import asdict, dataclass
from pathlib import Path

import instance_state
from darwin_docker_state import _daemon, selected_context
from state_relocation import RelocationError

ENROLL = "./sc darwin-provider enroll <LIMA_HOME> <instance> [--broker-ref <commit>]"
REMEDY = (
    f"Enroll the local Lima Docker provider with `{ENROLL}`; see "
    ".super-coder/docs/engine-ops.md for the host-alias firewall and external DNS settings"
)
NAME = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*")
SSH = "/usr/bin/ssh"


def _private_dir() -> Path:
    return instance_state._state_home(os.environ) / instance_state.STATE_VENDOR / "darwin-provider"


def _same_or_nested(left: Path, right: Path) -> bool:
    return left.is_relative_to(right) or right.is_relative_to(left)


@dataclass(frozen=True)
class Lima:
    lima_home: str
    instance: str
    ssh_config: str
    endpoint: str
    context: str
    daemon: str
    uid: int

    @classmethod
    def _derive(cls, home: Path, instance: str, context: str) -> Lima:
        if not home.is_absolute() or not NAME.fullmatch(instance):
            raise RelocationError("enrollment needs an absolute LIMA_HOME and a valid Lima instance name")
        home = home.resolve(strict=True)
        directory = home / instance
        config = directory / "ssh.config"
        sock = directory / "sock" / "docker.sock"
        endpoint, daemon, _ = _daemon(context)
        uid = os.geteuid()
        if (
            endpoint != f"unix://{sock}" or config.resolve(strict=True) != config
            or sock.resolve(strict=True) != sock
        ):
            raise RelocationError("the selected Docker Unix endpoint is not the enrolled Lima instance")
        for path, kind in ((config, stat.S_ISREG), (sock, stat.S_ISSOCK)):
            info = path.lstat()
            if info.st_uid != uid or not kind(info.st_mode) or (path == config and info.st_mode & 0o022):
                raise RelocationError(f"unsafe Lima provider artifact: {path}")
        for path in (home, directory, sock.parent):
            info = path.lstat()
            if info.st_uid != uid or info.st_mode & 0o022 or not stat.S_ISDIR(info.st_mode):
                raise RelocationError(f"unsafe Lima provider directory: {path}")
        return cls(str(home), instance, str(config), endpoint, context, daemon, uid)

    @classmethod
    def load(cls, context: str, *, endpoint: str | None = None, daemon: str | None = None) -> Lima:
        root = _private_dir()
        uid = os.geteuid()
        instance_state._ensure_owned_directory(root, "Lima enrollment directory", uid, create=False)
        path = root / "binding.json"
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != uid or stat.S_IMODE(info.st_mode) != 0o600:
                raise RelocationError("unsafe Lima enrollment record")
            binding = cls(**json.loads(path.read_text()))
            if (
                type(binding.uid) is not int or binding.uid != uid or binding.context != context
                or (endpoint is not None and endpoint != binding.endpoint)
                or (daemon is not None and daemon != binding.daemon)
                or cls._derive(Path(binding.lima_home), binding.instance, context) != binding
            ):
                raise RelocationError("the enrolled Lima owner, context or daemon changed")
        except (OSError, TypeError, ValueError) as exc:
            raise RelocationError("missing or invalid Lima enrollment") from exc
        return binding

    @classmethod
    def recorded(cls) -> Lima | None:
        """The enrollment as written, for a message only. Nothing is verified,
        so no caller may act on it; `load` is the check."""
        path = _private_dir() / "binding.json"
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                return None
            binding = cls(**json.loads(path.read_text()))
        except (OSError, TypeError, ValueError, instance_state.InstanceStateError):
            return None
        fields = (binding.lima_home, binding.instance, binding.context, binding.endpoint, binding.daemon)
        return binding if all(isinstance(value, str) for value in fields) else None

    def guard_mounts(self, sources: list[str]) -> None:
        sockets = Path("/private/tmp") / f"subfloor-brokers-{self.uid}"
        protected = (_private_dir().resolve(), Path(self.lima_home), Path(self.ssh_config), sockets)
        for source in sources:
            for item in protected:
                if _same_or_nested(Path(source).resolve(), item):
                    raise RelocationError(f"sandbox mount overlaps private Lima enrollment or provider state: {source}")

    def check_ssh_config(self) -> None:
        effective = subprocess.run(
            [SSH, "-G", "-F", self.ssh_config, f"lima-{self.instance}"],
            capture_output=True, text=True, check=True, timeout=6,
        )
        settings: dict[str, list[str]] = {}
        for line in effective.stdout.splitlines():
            key, _, value = line.partition(" ")
            settings.setdefault(key, []).append(value)
        if (
            any(settings.get(key) for key in ("localforward", "remoteforward", "dynamicforward"))
            or any(settings.get(key) != ["no"] for key in ("forwardagent", "forwardx11", "permitlocalcommand"))
            or any(settings.get(key, ["none"]) != ["none"] for key in ("proxycommand", "proxyjump", "remotecommand"))
            or settings.get("hostname") not in (["127.0.0.1"], ["localhost"], ["::1"])
        ):
            raise RelocationError("Lima SSH configuration adds a forward, proxy, command or credential delegation")


def bound_elsewhere(engine: Path, binding: Lima) -> str | None:
    """A notice when this checkout's installation is bound to another provider.

    Enrollment is one record per Mac account and may serve other installations,
    so it is not refused. It also does not move an installation whose sandbox
    state another provider holds, and the operator is told so here and not by
    the next `./sc runtime sandbox`.
    """
    from state_switch import SwitchControl

    try:
        if not instance_state.darwin_owner_managed(engine):
            return None
        native = instance_state.resolve(instance_config=engine / "instance.json", create=False)
        bound = SwitchControl(native).read(resume_migration=True, resume_release=True).binding
    except (RelocationError, instance_state.InstanceStateError, OSError):
        return None
    if (bound.context, bound.endpoint, bound.daemon) == (binding.context, binding.endpoint, binding.daemon):
        return None
    return (
        f"Note: the installation in {engine.parent} keeps its sandbox state on Docker context "
        f"'{bound.context}' at {bound.endpoint} (daemon {bound.daemon}).\n"
        "  This enrollment does not move it, and changing an installation's provider is not "
        "supported.\n"
        "  Its sandbox runtime needs that provider running, its context selected, and that "
        "provider enrolled again."
    )


def main(argv: list[str]) -> int:
    if argv in (["--help"], ["-h"]):
        print(f"usage: {ENROLL}")
        return 0
    broker_ref = argv[4] if len(argv) == 5 and argv[3] == "--broker-ref" else None
    if (sys.platform != "darwin" or os.environ.get("SC_SANDBOX") or
            not (len(argv) == 3 or broker_ref) or argv[0] != "enroll"):
        sys.exit(f"Run `{ENROLL}` from the Mac host")
    try:
        binding = Lima._derive(Path(argv[1]).expanduser(), argv[2], selected_context())
        binding.check_ssh_config()
        root = _private_dir()
        binding.guard_mounts([str(Path.cwd())])
        uid = os.geteuid()
        # Enrollment is often the first engine command on a Mac, so it may be
        # the one that creates the vendor directory the installer then checks.
        instance_state._ensure_private_namespace(root.parent, uid, create=True)
        instance_state._ensure_owned_directory(root, "Lima enrollment directory", uid, create=True)
        if broker_ref:
            from darwin_broker_code import install

            install(root, broker_ref)
        instance_state._atomic_write_json(root / "binding.json", asdict(binding), uid, label="Lima enrollment")
    except (RelocationError, instance_state.InstanceStateError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"Darwin provider enrollment: {exc}")
    print(f"Enrolled Lima {binding.instance} on context {binding.context} (daemon {binding.daemon})")
    notice = bound_elsewhere(Path(__file__).resolve().parents[1], binding)
    if notice:
        print(notice, file=sys.stderr)
    return 0


if __name__ == "__main__":
    from cli_entry import run_cli

    raise SystemExit(run_cli(main, sys.argv[1:]))
